import sys
import os
import json
import math
import netCDF4
import numpy as np
import pandas as pd
import gsw
from shutil import copyfile
from envass import qualityassurance
from datetime import datetime, timedelta
from scipy.ndimage import uniform_filter1d, median_filter
import tkinter as tk
from tkinter import filedialog
from tkinter import ttk
import xarray as xr


def copyFiles(outfolder, infolder):
    filelist = []
    for path, subdirs, files in os.walk(infolder):
        for name in files:
            filelist.append(os.path.join(path, name))

    copied = []
    for file in filelist:
        if ".TOB" in file and not os.path.isfile(os.path.join(outfolder, os.path.basename(file))):
            path_arr = os.path.basename(file).split(".")
            new_file = "{}__{}.{}".format(os.path.basename(os.path.dirname(file)), path_arr[0], path_arr[1])
            copyfile(file, os.path.join(outfolder, new_file))
            copied.append(file)
    return copied


def is_number(n):
    try:
        float(n)
    except ValueError:
        return False
    else:
        return True


def check_valid_profile(data, value):
    if float(np.nanmax(data)) > float(value):
        return True
    else:
        return False


def strip_metadata(metadata):
    return metadata.replace(" ", "").split(":")[1]

def load_lake_outline(path, buffer_m=0.0, utm_epsg=32735):
    """
    Load the lake outline (shapefile or any format readable by geopandas) to validate profile coordinates.
    Input:
        path: path to the outline file (e.g. Lake_Kivu.shp, with its .shx, .dbf and .prj in the same folder)
        buffer_m: tolerance [m] added around the outline to account for the approximate shoreline
        utm_epsg: metric projection used to apply the buffer (EPSG:32735 = UTM zone 35S, covering Lake Kivu)
    Output:
        Prepared shapely geometry in WGS84 (lon, lat), to be used with in_lake()
    """
    import geopandas as gpd
    from shapely.prepared import prep
    if not os.path.isfile(path):
        raise FileNotFoundError("Lake outline file not found: {}".format(path))
    lake = gpd.read_file(path).to_crs(epsg=utm_epsg)
    outline = lake.geometry.union_all() if hasattr(lake.geometry, "union_all") else lake.geometry.unary_union
    if buffer_m:
        outline = outline.buffer(buffer_m)
    outline = gpd.GeoSeries([outline], crs=utm_epsg).to_crs(epsg=4326).iloc[0]
    return prep(outline)

def in_lake(latitude, longitude, lake):
    """
    Return True if the point (latitude, longitude) [°, WGS84] falls in the lake outline from load_lake_outline().
    Missing (NaN) or infinite coordinates return False.
    """
    from shapely.geometry import Point
    if not (np.isfinite(latitude) and np.isfinite(longitude)):
        return False
    return lake.contains(Point(longitude, latitude))

def valid_location(latitude, longitude, lake, default=None):
    """
    Return True if a profile position is valid for Level 3: numeric, finite, in the lake outline and
    not equal to the placeholder position default=(lat, lon) (ctd.__init__ value kept by old Level 2 files).
    latitude/longitude can be scalars or 1-element arrays (as read from a Level 2B file).
    """
    try:
        lat = float(np.ma.filled(np.ma.asarray(latitude, dtype=float), np.nan).ravel()[0])
        lon = float(np.ma.filled(np.ma.asarray(longitude, dtype=float), np.nan).ravel()[0])
    except (ValueError, TypeError, IndexError):
        return False
    if default is not None and np.isclose(lat, float(default[0])) and np.isclose(lon, float(default[1])):
        return False
    return in_lake(lat, lon, lake)

def drop_profiles_without_location(data_nc, lake, default=None, time_label="time"):
    """
    Remove from a Level 3 data dictionary (variables -> arrays, time as last dimension) the profiles
    whose position is not valid (see valid_location).
    Outputs:
        data_nc: filtered dictionary (modified in place)
        removed_times: times [s since 1970] of the removed profiles
    """
    if not data_nc:
        return data_nc, np.array([])
    if "latitude" not in data_nc or "longitude" not in data_nc:
        raise KeyError("Level 3 data have no latitude/longitude: positions cannot be validated")
    ntime = len(data_nc[time_label])
    keep = np.array([valid_location(la, lo, lake, default) for la, lo in zip(data_nc["latitude"], data_nc["longitude"])], dtype=bool)
    removed_times = np.asarray(data_nc[time_label])[~keep]
    if keep.all():
        return data_nc, removed_times
    for key, values in data_nc.items():
        values = np.asarray(values)
        if key == "depth_interp": # Depth dimension, not a profile variable
            continue
        if values.ndim == 1 and values.shape[0] == ntime:
            data_nc[key] = values[keep]
        elif values.ndim == 2 and values.shape[1] == ntime:
            data_nc[key] = values[:, keep]
    return data_nc, removed_times

def fixed_grid_resample_guide(data, grid):
    resample = []
    for g in grid:
        for j in range(len(data)):
            if data[j] > g or j >= len(data) - 1:
                resample.append({"index": False})
                break
            elif data[j] <= g < data[j + 1]:
                itp = (g - data[j]) / (data[j + 1] - data[j])
                resample.append({"index": j, "interpolation": itp})
                break
    return resample


def resample(guide, data):
    out = []
    for i in range(len(guide) - 1):
        if not guide[i]["index"]:
            out.append(np.nan)
        else:
            value = ((data[guide[i]["index"] + 1] - data[guide[i]["index"]]) * guide[i]["interpolation"]) + data[guide[i]["index"]]
            out.append(value)
    out.append(np.nan)
    return out


def index_of_max(arr):
    return np.argmax(np.array(arr))


def position_in_array(arr, value):
    for i in range(len(arr)):
        if value < arr[i]:
            return i
    return len(arr)


def round_to_days(dt, n):
    day = math.floor(dt.day / n)*n
    if day < 10:
        return "0" + str(day)
    else:
        return str(day)


def advanced_quality_flags(df, json_path="quality_assurance.json"):
    """
        input :
            - df is a dataframe of level 1B where basic check have been performed
            - json path: path for the advanced quality check json file, produced by the jupyter notebook
        output:
            - dictionnary where the dataframe is stored with updated advanced quality checks
        """
    quality_assurance_dict = json.load(open(json_path))
    var_name = quality_assurance_dict.keys()
    advanced_df = df.copy()
    for var in var_name:
        if quality_assurance_dict[var]:
            if var in advanced_df.keys(): 
                qa = qualityassurance(np.array(df[var]), np.array(df["time"]), **quality_assurance_dict[var]["advanced"])
                advanced_df[var + "_qual"].values[np.array(qa, dtype=bool)] = 1
    return advanced_df


def json_converter(qa):
    for keys in qa.keys():
        try:
            if qa[keys]["simple"]["bounds"][0] == "-inf":
                qa[keys]["simple"]["bounds"][0] = -np.inf
            if qa[keys]["simple"]["bounds"][1] == "inf":
                qa[keys]["simple"]["bounds"][1] = np.inf
        except:pass
    try:
        if qa["time"]["simple"]["bounds"][1] == "now":
            qa["time"]["simple"]["bounds"][1] = datetime.now().timestamp()
        return qa
    except:
        return qa
    
    
def log(str, indent=0, start=False,printlog=True):
    if printlog:
        if start:
            out = "\n" + str + "\n"
            with open("log.txt", "w") as file:
                file.write(out + "\n")
        else:
            out = datetime.now().strftime("%H:%M:%S.%f") + (" " * 3 * (indent + 1)) + str
            with open("log.txt", "a") as file:
                file.write(out + "\n")
        print(out)


def error(str):
    out = datetime.now().strftime("%H:%M:%S.%f") + "   ERROR: " + str
    with open("log.txt", "a") as file:
        file.write(out + "\n")
    raise ValueError(str)


def find_closest_index(arr, value):
    return min(range(len(arr)), key=lambda i: abs(arr[i] - value))


def is_number(n):
    try:
        float(n)
    except ValueError:
        return False
    else:
        return True


def isnt_number(n):
    try:
        float(n)
    except ValueError:
        return True
    else:
        return False

def first_centered_differences(x, y, fill=False): 
    if x.size != y.size:
        log("first-centered differences: vectors do not have the same size")
    dy = np.full(x.size, np.nan)
    iif = np.where((np.isfinite(x)) & (np.isfinite(y)))[0]
    if iif.size == 0:
        return dy
    x0 = x[iif]
    y0 = y[iif]
    dy0 = np.full(x0.size, np.nan)
    dy0[0] = (y0[1] - y0[0]) / (x0[1] - x0[0])
    dy0[-1] = (y0[-1] - y0[-2]) / (x0[-1] - x0[-2])
    dy0[1:-1] = (y0[2:] - y0[0:-2]) / (x0[2:] - x0[0:-2])

    dy[iif] = dy0

    if fill:
        dy[0:iif[0]] = dy[iif[0]]
        dy[iif[-1] + 1:] = dy[iif[-1]]
    return dy


def default_salinity_temperature(temperature):
    return 1.8626 - 0.052908 * temperature + 0.00093057 * temperature ** 2 - 6.78e-6 * temperature ** 3

def fcond20_temperature_Kivu(temperature):
    # Compute f(T)=cond_20/cond(T)
    # Based on measurements in Lake Kivu by N. Gruber and A. Wüest in 2002
    return (-6E-06*temperature**3+0.0008*temperature**2-0.0465*temperature+1.6636)

def salinity(Temp, Cond, y_cond, temperature_func= default_salinity_temperature):
    ft = temperature_func(Temp)
    cond20 = ft * Cond * 1000 # uS/cm
    salin = y_cond * cond20 # g/kg
    return salin

def salinity_Kivu(Temp, Cond,temperature_func=fcond20_temperature_Kivu):
    # Compute salinity from conductivity
    # Based on measurements in Lake Kivu by N. Gruber and A. Wüest in 2002
    ft = temperature_func(Temp)
    cond20 = ft * Cond * 1000 # uS/cm
    #salin=3E-08*cond20**2 + 0.001*cond20 - 0.0351 # g/kg
    salin=3.47006E-08*cond20**2 + 1.01066E-3*cond20 - 3.50888E-2 # g/kg (full digits)
    return salin, cond20/1000

def density(temperature, salinity,press=0,C_CH4=0,C_CO2=0,beta_CH4=-1.25E-3,beta_CO2=0.25E-3):
    # C_CH4 and C_CO2 must be provided in g/L
    # Density from Chen & Millero (1986):
    rho = 1e3 * (
                0.9998395 + 6.7914e-5 * temperature - 9.0894e-6 * temperature ** 2 + 1.0171e-7 * temperature ** 3 -
                1.2846e-9 * temperature ** 4 + 1.1592e-11 * temperature ** 5 - 5.0125e-14 * temperature ** 6 + (
                    8.181e-4 - 3.85e-6 * temperature + 4.96e-8 * temperature ** 2) * salinity)
    # Approach: use the previous estimate of rho to calculate the next one (another option would be to use the same reference density for all estimates)
    if isinstance(C_CH4,np.ndarray) or (not C_CH4==0):
        rho=rho*(1+beta_CH4*C_CH4)
        
    if isinstance(C_CO2,np.ndarray) or (not C_CO2==0):
        rho=rho*(1+beta_CO2*C_CO2) 
        
    if isinstance(press,np.ndarray) or (not press==0) and (len(press)==len(temperature)):
        K=19652.17+148.113*temperature-2.293*temperature**2 + 1.256*1e-2*temperature**3\
 -4.18*1e-5*temperature**4+(3.2726-2.147*1e-4*temperature+1.128*1e-4*temperature**2)*press/10+(53.238-0.313*temperature+5.728*1e-3*press/10)*salinity
        rho=rho/(1-0.1*press/K)
        
        
    return rho


def density_Kivu(temperature, salinity,press=0,C_CH4=0,C_CO2=0,beta_S=0.75E-3,beta_CH4=-1.25E-3,beta_CO2=0.284E-3):
    # C_CH4 and C_CO2 must be provided in g/L
    # beta coefficients from Schmid et al., 2004
    rho_T = 1e3 * (
                0.9998395 + 6.7914e-5 * temperature - 9.0894e-6 * temperature ** 2 + 1.0171e-7 * temperature ** 3 -
                1.2846e-9 * temperature ** 4 + 1.1592e-11 * temperature ** 5 - 5.0125e-14 * temperature ** 6)
    
    contrib_S=beta_S*salinity
    # Approach: use the previous estimate of rho to calculate the next one (another option would be to use the same reference density for all estimates)
    if isinstance(C_CH4,np.ndarray) or (not C_CH4==0):
        contrib_CH4=beta_CH4*C_CH4
    else:
        contrib_CH4=0
        
    if isinstance(C_CO2,np.ndarray) or (not C_CO2==0):
        contrib_CO2=beta_CO2*C_CO2
    else:
        contrib_CO2=0
        
    rho=rho_T*(1+contrib_S+contrib_CH4+contrib_CO2)
        
    if isinstance(press,np.ndarray) or (not press==0) and (len(press)==len(temperature)):
        K=19652.17+148.113*temperature-2.293*temperature**2 + 1.256*1e-2*temperature**3\
 -4.18*1e-5*temperature**4+(3.2726-2.147*1e-4*temperature+1.128*1e-4*temperature**2)*press/10+(53.238-0.313*temperature+5.728*1e-3*press/10)*salinity
        rho=rho/(1-0.1*press/K)
        
        
    return rho



def Gamma_adiabatic(T, S, p, lat=46.):
    # alpha = sw.alpha(S, T, p)
    # cp = sw.cp(S, T, p)
    # Gamma = sw.g(lat) * alpha * (T - 273.15) / cp
    alpha=gsw.alpha(S, T, p)
    cp=gsw.cp_t_exact(S, T, p)
    Gamma = gsw.grav(lat, 0) * alpha * (T - 273.15) / cp
    return Gamma

def mask_single_data(data, mask):
    try:
        idx = mask > 0
        data = data.astype(float)
        data[idx] = np.nan
        return data
    except:
        print("Masking failed")
        return data


def potential_temperature(T, S, p, z, lat=46.2):
    iif = np.where(np.isfinite(T) & np.isfinite(S) & np.isfinite(p) & np.isfinite(z))
    PT = np.full(T.size, np.nan)
    T = T[iif]
    p = p[iif]
    z = z[iif]
    S = S[iif]
    pt0 = np.copy(T)
    n = pt0.size
    pt1 = np.full(n, np.nan)
    iterate = True
    j = 0
    while iterate:
        intGamma = np.zeros(n)
        for i in range(1, n):
            Gamma0 = Gamma_adiabatic(pt0, S[i], p, lat)
            intGamma[i] = np.trapz(Gamma0[0:i + 1], x=z[0:i + 1])
        pt1 = T + intGamma
        j += 1
        if j > 100 or np.nanmax(np.abs(pt1 - pt0)) < 1e-3:
            iterate = False
        else:
            pt0 = np.copy(pt1)

    PT[iif] = pt1
    return PT

def potential_temperature_gsw(T, S, p, p_ref):
    """
    Calculates potential temperature.
    Parameters
    ----------
    s(p) : array_like
        salinity [psu (PSS-78)]
    t(p) : array_like
        temperature [℃ (ITS-90)]
    p : array_like
        pressure [db].
    pr : array_like
        reference pressure [db], default = 0
    Returns
    -------
    pt : array_like
        potential temperature relative to PR [℃ (ITS-90)]
    """
    return gsw.pt_from_t(S, T, p, p_ref)


def oxygen_saturation(T, S, altitude=372., lat=46.2, units="mgl"):
    # calculates oxygen saturation in mg/l according to Garcia-Benson
    # to be coherent with Hannah
    if units != "mgl" and units != "mll":
        units = "mgl"
    mgL_mlL = 1.42905
    mmHg_mb = 0.750061683
    mmHg_inHg = 25.3970886
    standard_pressure_sea_level = 29.92126
    standard_temperature_sea_level = 15 + 273.15
    gravitational_acceleration = gr = gsw.grav(lat, 0)
    air_molar_mass = 0.0289644
    universal_gas_constant = 8.31447
    baro = (1. / mmHg_mb) * mmHg_inHg * standard_pressure_sea_level * np.exp(
        (-gravitational_acceleration * air_molar_mass * altitude) / (
                    universal_gas_constant * standard_temperature_sea_level))
    u = 10 ** (8.10765 - 1750.286 / (235 + T))
    press_corr = (baro * mmHg_mb - u) / (760 - u)

    Ts = np.log((298.15 - T) / (273.15 + T))
    lnC = 2.00907 + 3.22014 * Ts + 4.0501 * Ts ** 2 + 4.94457 * Ts ** 3 + -0.256847 * Ts ** 4 + 3.88767 * Ts ** 5 - S * (
                0.00624523 + 0.00737614 * Ts + 0.010341 * Ts ** 2 + 0.00817083 * Ts ** 3) - 4.88682e-07 * S ** 2
    O2sat = np.exp(lnC)
    if units == "mll":
        O2sat = O2sat * press_corr
    elif units == "mgl":
        O2sat = O2sat * mgL_mlL * press_corr

    return O2sat


def parse_file(input_file_path, string):
    # Define the parameters used to read the files based on the data after the selected string
    valid = True
    start_date=''
    time_interval=np.nan # [s]
    with open(input_file_path, encoding="utf8", errors='ignore') as f:
        lines = f.readlines()
    for i in range(len(lines)):
        if 'start_time' in lines[i]: # For cnv files
            if lines[i].find("[Instrument")==-1:
                start_date_str=lines[i][lines[i].find("start_time")+13:lines[i].find("\n")]
            else:
                start_date_str=lines[i][lines[i].find("start_time")+13:lines[i].find("[Instrument")-1]
            start_date=datetime.strptime(start_date_str,'%b %d %Y %H:%M:%S')
        if 'interval = seconds' in lines[i]: # For cnv files
            time_interval=float(lines[i][lines[i].find(":")+2:lines[i].find("\n")]) # [s]
            
        if string in lines[i]: # keyword indicating the start of the data
            break
    if input_file_path[-4:]=='.TOB':
        #date_format = "%m/%d/%Y %H:%M:%S"
        columns = lines[i + 2].replace(";", "").split() 
        columns.pop(0)
        columns = rename_duplicates(columns)
        units = lines[i + 3].replace(";", "").replace("[", "").replace("]", "").split()
        skip_rows = i + 5
        n = 0
        while len(lines[i + 5].split()) - 1 > len(columns):
            columns.append(n)
            n = n + 1
        if len(lines) <= skip_rows + 1 or len(columns) < 5:
            valid=False
    elif input_file_path[-4:]=='.cnv':
        skip_rows=i+1
        # First cell: variables of interest from CTD class; second cell: names from cnv files
        variables_equivalent=[['Minutes','Depth','Temp','Temp','pH','Fluo','Cond','DO_mg','Flag'],
                              ['timeM','depFM','tv290C','t090C','ph','flECO-AFL','c0uS/cm','sbeox0Mg/L','flag']] 
        
        # Get the column names and units
        columns=[]
        units=[]
        for krow in range(0,i):
            if '# name' in lines[krow] or '#	name' in lines[krow]:
                # Get the variable name
                ind_equal=lines[krow].find('=')
                ind_dots=lines[krow].find(':')
                name_col=lines[krow][ind_equal+2:ind_dots]
                if name_col in variables_equivalent[1]: # Name of the column is part of the variables to export
                    name_col=variables_equivalent[0][variables_equivalent[1].index(name_col)] # Replace the variable name by the names from CTD objects
                columns.append(name_col)
                
                # Get the units
                if lines[krow].find('[')==-1: # No unit specified
                    units.append('_')
                else:
                    units.append(lines[krow][lines[krow].find('[')+1:lines[krow].find(']')])
 
        # Should match the variable names and units of CTD class to save the variables
        #columns=['Minutes','Depth','Temp','pH','Fluo','Cond','Flag'] 
        #units=['min','m','degC','_','mg/m^3','uS/cm','_']
        #valid=True
        #date_format='%b %d %Y %H:%M:%S'
        
    # Do not return date_format anymore because this variable is not used by ctd.read_raw_data
    return skip_rows, columns, units, valid, start_date, time_interval,

        
def rename_duplicates(arr):
    out = []
    d = {}

    for i in arr:
        d.setdefault(i, -1)
        d[i] += 1

        if d[i] >= 1:
            out.append('%s%d' % (i, d[i]))
        else:
            out.append(i)
    return out



def check_variable(variable, unit, columns, units):
    if variable in columns:
        for i in range(len(columns)):
            if variable == columns[i]:
                break
        if units[i] in unit: 
            return True
        else:
            log("{} needs unit [{}] but has unit [{}]".format(variable, unit, units[i]))
            return False
    else:
        return False

    
def parse_time(df, variable, name, columns, units, ref_date,day_month=True): 
    """
    Function description
    Structure:  
        - First level of if-else-statements checks if  AM or PM exists. 
        - Second level of if-else-statements checks what the column names for the date and time are.
        - The third level of if-else-statements is only triggered, if AM or PM exists and localizes in which column AM/PM 
        is located. The statement then adjusts the column headers of the dataframe by giving the column with AM/ PM the header "0
    Inputs:
        - day_month: if True, day is before month (only applied for format xx/xx/xxxx without AM/PM)         
    Output:
        New dataframe column with parsed time in it.
        Dataframe with adjusted column headers.
    """  
    AM_PM=["AM", "AM?", "AM.?", "PM", "PM?", "PM.?"]
    res = [ele for ele in AM_PM if(ele in df.values[0])] # Check if AM or PM or similar is present in the first row of the dataframe
    if "IntD" in columns and "IntT" in columns:     
        df=df.rename(columns = {'IntD':'Date', 'IntT':'Time'})
        columns[columns.index('IntD')]='Date'
        columns[columns.index('IntT')]='Time'
    elif "IntDT" in columns and "IntDT1" in columns:
        df=df.rename(columns = {'IntDT':'Date', 'IntDT1':'Time'})
        columns[columns.index('IntDT')]='Date'
        columns[columns.index('IntDT1')]='Time'
    elif "IntT" in columns and "IntT1" in columns:
        df=df.rename(columns = {'IntT':'Date', 'IntT1':'Time'})
        columns[columns.index('IntT')]='Date'
        columns[columns.index('IntT1')]='Time'
    elif "IntD" in columns and "IntD1" in columns:
        df=df.rename(columns = {'IntD':'Date', 'IntD1':'Time'})
        columns[columns.index('IntD')]='Date'
        columns[columns.index('IntD1')]='Time'
    else:
        raise ValueError("Cannot process unrecognised file.")
        
    if ":" in df["Date"][df.index[0]]: #Flip date and time
        hourdata=df["Date"]
        df["Date"]=df["Time"]
        df["Time"]=hourdata

    if bool(res)==True:
        dateformat="%m/%d/%Y %H:%M:%S"
            
        if bool([ele for ele in AM_PM if(ele in list(df["Time"]))])==True:
            df=df.rename(columns = {'Date':'Time', 'Time':'Date'}) # reverse time and date
            ind_date=columns.index('Date')
            ind_time=columns.index('Time')
            columns[ind_date]='Time'
            columns[ind_time]='Date'
        
        elif bool([ele for ele in AM_PM if(ele in list(df["Date"]))])==True: 
            # Invert column names
            columns[columns.index('Date')]='AMPM'
            columns[columns.index(0)]='Date'
            # del columns[-1]
            # columns.insert(columns.index("Date"), 0) 
            df.columns = columns
            if "?" in str([ele for ele in AM_PM if(ele in list(df["Date"]))]):
                df=df.replace({0:{'\?':'','\.':''}},regex=True) # Remove ? and .
            try:
                datetime_arr = pd.to_datetime(df["Date"] + " " + df["Time"], format=dateformat, dayfirst=True)
                arr = list(datetime_arr.values.astype(float) / 10 ** 9)
                # if ref_date and abs(arr[0] - ref_date) > 30*24*60*60:
                #     arr = list(
                #         datetime_arr.values.astype(float) / 10 ** 9)
                # df["time"] = arr
                # return df
            except Exception:
                log("Datetime file parse failed")
                raise
        
        elif bool([ele for ele in AM_PM if(ele in list(df[0]))])==True:
            if "?" in str([ele for ele in AM_PM if(ele in list(df[0]))]):
                df=df.replace({0:{'\?':'','\.':''}},regex=True) # Remove ? and .
            
            if ("-" in df["Date"][df.index[0]]):
                try:
                    datetime_arr = pd.to_datetime(df["Date"]+" "+df["Time"]+" "+df[0],format="%d-%b-%y %I:%M:%S %p") 
                except Exception:
                    try:
                        datetime_arr = pd.to_datetime(df["Date"]+" "+df["Time"]+" "+df[0],format="%d-%b-%y %I:%M:%S") 
                    except Exception:
                        raise Exception("Datetime file parse failed")    
            else:
                try:
                    datetime_arr = pd.to_datetime(df["Date"]+" "+df["Time"]+" "+df[0],format="%m/%d/%Y %I:%M:%S %p") 
                except Exception:
                    try:
                        datetime_arr = pd.to_datetime(df["Date"]+" "+df["Time"]+" "+df[0],format="%m/%d/%Y %I:%M:%S") 
                    except Exception:
                        raise Exception("Datetime file parse failed")  
            arr = list(datetime_arr.values.astype(float) / 10 ** 9)
            # df["time"] = arr
            # return df 
            # try:
            #     datetime_arr = pd.to_datetime(df["Date"]+" "+df["Time"]+" "+df[0],format="%m/%d/%Y %I:%M:%S %p")
            #     arr = list(datetime_arr.values.astype(float) / 10 ** 9)
            #     # if ref_date and abs(arr[0] - ref_date) > 30*24*60*60:
            #     #     arr = list(
            #     #         datetime_arr.values.astype(float) / 10 ** 9)
            #     df["time"] = arr
            #     return df
            # except Exception:
            #     datetime_arr = pd.to_datetime(df["Date"]+" "+df["Time"]+" "+df[0],format="%d-%b-%y %I:%M:%S %p")
            #     arr = list(datetime_arr.values.astype(float) / 10 ** 9)
            #     # if ref_date and abs(arr[0] - ref_date) > 30 * 24 * 60 * 60:
            #     #     arr = list(
            #     #         datetime_arr.values.astype(float) / 10 ** 9)
            #     df["time"] = arr
            #     return df
        else:
            del columns[-1]
            columns.insert(columns.index("Time")+1, 0)
            df.columns = columns
            units.insert(columns.index(0), 0)
            if "?" in str([ele for ele in AM_PM if(ele in list(df[0]))]):
                df=df.replace({0:{'\?':'','\.':''}},regex=True) # Remove ? and .

            try:
                try:
                    datetime_arr = pd.to_datetime(df["Date"]+" "+df["Time"]+" "+df[0],format="%m/%d/%Y %I:%M:%S %p")
                except Exception:
                    try:
                        datetime_arr = pd.to_datetime(df["Date"]+" "+df["Time"]+" "+df[0],format="%d-%b-%y %I:%M:%S %p")
                    except Exception:
                        datetime_arr = pd.to_datetime(df["Date"]+" "+df["Time"]+" "+df[0],format="%Y-%m-%d %I:%M:%S %p")
                arr = list(datetime_arr.values.astype(float) / 10 ** 9)
                # if ref_date and abs(arr[0] - ref_date) > 30*24*60*60:
                #     arr = list(
                #         datetime_arr.values.astype(float) / 10 ** 9)
                # df["time"] = arr
                # return df
            except Exception:
                breakpoint()
                log("Datetime file parse failed")
                raise
    else:           
            if ("-" in df["Date"][df.index[0]]) and df["Date"][df.index[0]].find("-")==2:
                try:
                    dateformat='%d-%b-%y %H:%M:%S'
                    arr = pd.to_datetime(df["Date"] + " " + df["Time"], format=dateformat).values.astype(float) / 10 ** 9
                except Exception:
                    try:
                        dateformat='%d-%b-%y %H:%M:%S %p'
                        arr = pd.to_datetime(df["Date"] + " " + df["Time"], format=dateformat).values.astype(float) / 10 ** 9
                    except Exception:
                        breakpoint()
                        raise Exception("Datetime file parse failed")    
            elif ("-" in df["Date"][df.index[0]]) and df["Date"][df.index[0]].find("-")==4:
                try:
                    dateformat='%Y-%m-%d %H:%M:%S'
                    arr = pd.to_datetime(df["Date"] + " " + df["Time"], format=dateformat).values.astype(float) / 10 ** 9
                except Exception:
                    try:
                        dateformat='%Y-%m-%d %H:%M:%S %p'
                        arr = pd.to_datetime(df["Date"] + " " + df["Time"], format=dateformat).values.astype(float) / 10 ** 9
                    except Exception:
                        breakpoint()
                        raise Exception("Datetime file parse failed")   
            else:
                try:
                    dateformat='%m/%d/%Y %H:%M:%S'
                    arr = pd.to_datetime(df["Date"] + " " + df["Time"], format=dateformat).values.astype(float) / 10 ** 9
                except Exception:
                    try:
                        dateformat='%m/%d/%Y %H:%M:%S %p'
                        arr = pd.to_datetime(df["Date"] + " " + df["Time"], format=dateformat).values.astype(float) / 10 ** 9
                    except Exception:
                        try: 
                            dateformat='%d/%m/%Y %H:%M:%S'
                            arr = pd.to_datetime(df["Date"] + " " + df["Time"], format=dateformat).values.astype(float) / 10 ** 9
                        except Exception:
                            try:
                                dateformat='%d/%m/%Y %H:%M:%S %p'
                                arr = pd.to_datetime(df["Date"] + " " + df["Time"], format=dateformat).values.astype(float) / 10 ** 9
                            except Exception:
                                breakpoint()
                                raise Exception("Datetime file parse failed")
                
                
                #arr = pd.to_datetime(df["Date"] + " " + df["Time"], dayfirst=day_month,dayfirst=day_month).values.astype(float) / 10 ** 9
    if ref_date and abs(arr[0] - ref_date) > 30*24*60*60: # More than a month of difference between reference date --> invert day and month 
        ind_day=dateformat.find('%d')
        if '%b' in dateformat:
            month_format='%b'    
        else:
            month_format='%m'
        ind_month=dateformat.find(month_format) 
        dateformat=dateformat[:ind_day]+month_format+dateformat[ind_day+2:]
        dateformat=dateformat[:ind_month]+'%d'+dateformat[ind_month+2:]
        arr = pd.to_datetime(df["Date"] + " " + df["Time"], format=dateformat).values.astype(float) / 10 ** 9
    
    df["time"] = arr
    return df 
        
         
    #--------------------------------------------------
    # Previous code:      
                
        
    #     if "IntD" in columns and "IntT" in columns:            
    #         if bool([ele for ele in AM_PM if(ele in list(df["IntD"]))])==True:
    #             input("Press Enter to continue...")
    #             breakpoint()
    #             del columns[-1]
    #             columns.insert(columns.index("IntD"), 0) 
    #             df.columns = columns
    #             try:
    #                 #datetime_arr = pd.to_datetime(df["IntD"]+" "+df["IntT"]+" "+df[0],format="%m/%d/%Y %I:%M:%S %p")
    #                 datetime_arr = pd.to_datetime(df["IntD"] + " " + df["IntT"], format=dateformat, dayfirst=True)
    #                 try:
    #                     datetime_arr[df[df["IntD"] == "PM"].index] = datetime_arr[df[df["IntD"] == "PM"].index] + timedelta(hours=12)
    #                 except: pass
    #                 idx = np.argmin(np.diff(datetime_arr))
    #                 if np.diff(datetime_arr)[idx].astype("float")<0:
    #                     datetime_arr[idx+1:] = np.copy(datetime_arr[idx+1:]+timedelta(hours=12))
    #                 arr = list(datetime_arr.values.astype(float) / 10 ** 9)
    #                 if ref_date and abs(arr[0] - ref_date) > 30*24*60*60:
    #                     arr = list(
    #                         datetime_arr.values.astype(float) / 10 ** 9)
    #                 df["time"] = arr
    #                 return df
    #             except:
    #                 log("Datetime file parse failed")
    #                 raise
    #         if bool([ele for ele in AM_PM if(ele in list(df[0]))])==True:
    #             if "?" in str([ele for ele in AM_PM if(ele in list(df[0]))]):
    #                 df=df.replace({0:{'\?':'','\.':''}},regex=True) # Remove ? and .
    #                 # for k_row in df.index: # Remove ? and .
    #                 #     timestr=df.loc[k_row,0]
    #                 #     timestr=timestr.replace('?','')
    #                 #     timestr=timestr.replace('.','')
    #                 #     df.loc[k_row,0]=timestr
    #             try:
    #                 datetime_arr = pd.to_datetime(df["IntD"]+" "+df["IntT"]+" "+df[0],format="%m/%d/%Y %I:%M:%S %p")
    #                 # datetime_arr = pd.to_datetime(df["IntD"] + " " + df["IntT"], format=dateformat, dayfirst=True)
    #                 # try:
    #                 #     datetime_arr[df[df[0] == "PM"].index] = datetime_arr[df[df[0] == "PM"].index] + timedelta(hours=12)
    #                 # except: pass
    #                 # idx = np.argmin(np.diff(datetime_arr))
    #                 # if np.diff(datetime_arr)[idx].astype("float")<0:
    #                 #     datetime_arr[idx+1:] = np.copy(datetime_arr[idx+1:]+timedelta(hours=12))
    #                 arr = list(datetime_arr.values.astype(float) / 10 ** 9)
    #                 if ref_date and abs(arr[0] - ref_date) > 30*24*60*60:
    #                     arr = list(
    #                         datetime_arr.values.astype(float) / 10 ** 9)
    #                 df["time"] = arr
    #                 return df
    #             except:
    #                 datetime_arr = pd.to_datetime(df["IntD"]+" "+df["IntT"]+" "+df[0],format="%d-%b-%y %I:%M:%S %p")
    #                 # datetime_arr = pd.to_datetime(df["IntD"] + " " + df["IntT"], format="%d-%b-%y %H:%M:%S")
    #                 # try:
    #                 #     datetime_arr[df[df[0] == "PM"].index] = datetime_arr[df[df[0] == "PM"].index] + timedelta(
    #                 #         hours=12)
    #                 # except:
    #                 #     pass
    #                 # idx = np.argmin(np.diff(datetime_arr))
    #                 # if np.diff(datetime_arr)[idx].astype("float") < 0:
    #                 #     datetime_arr[idx + 1:] = np.copy(datetime_arr[idx + 1:] + timedelta(hours=12))
    #                 arr = list(datetime_arr.values.astype(float) / 10 ** 9)
    #                 if ref_date and abs(arr[0] - ref_date) > 30 * 24 * 60 * 60:
    #                     arr = list(
    #                         datetime_arr.values.astype(float) / 10 ** 9)
    #                 df["time"] = arr
    #                 return df

    #         else:
    #             del columns[-1]
    #             columns.insert(columns.index("IntT")+1, 0)
    #             df.columns = columns
    #             units.insert(columns.index(0), 0)
    #             if "?" in str([ele for ele in AM_PM if(ele in list(df[0]))]):
    #                 df=df.replace({0:{'\?':'','\.':''}},regex=True) # Remove ? and .
    #                 # for k_row in df.index: # Remove ? and .
    #                 #     timestr=df.loc[k_row,0]
    #                 #     timestr=timestr.replace('?','')
    #                 #     timestr=timestr.replace('.','')
    #                 #     df.loc[k_row,0]=timestr
    #             try:
    #                 datetime_arr = pd.to_datetime(df["IntD"]+" "+df["IntT"]+" "+df[0],format="%m/%d/%Y %I:%M:%S %p")
    #                 # datetime_arr = pd.to_datetime(df["IntD"] + " " + df["IntT"], format=dateformat, dayfirst=True)
    #                 # try:
    #                 #     datetime_arr[df[df[0] == "PM"].index] = datetime_arr[df[df[0] == "PM"].index] + timedelta(hours=12) 
    #                 # except: pass
    #                 # idx = np.argmin(np.diff(datetime_arr))
    #                 # if np.diff(datetime_arr)[idx].astype("float")<0:
    #                 #     datetime_arr[idx+1:] = np.copy(datetime_arr[idx+1:]+timedelta(hours=12))
    #                 arr = list(datetime_arr.values.astype(float) / 10 ** 9)
    #                 if ref_date and abs(arr[0] - ref_date) > 30*24*60*60:
    #                     arr = list(
    #                         datetime_arr.values.astype(float) / 10 ** 9)
    #                 df["time"] = arr
    #                 return df
    #             except:
    #                 log("Datetime file parse failed")
    #                 raise
        
    #     if "IntDT" in columns and "IntDT1" in columns:
    #         if bool([ele for ele in AM_PM if(ele in list(df["IntDT1"]))])==True:
    #             del columns[-1]
    #             columns.insert(columns.index("IntDT1"), 0) 
    #             df.columns=columns
    #             if "?" in str([ele for ele in AM_PM if(ele in list(df["IntDT1"]))]):
    #                 df=df.replace({0:{'\?':'','\.':''}},regex=True) # Remove ? and .
    #                 # for k_row in df.index: # Remove ? and .
    #                 #     timestr=df.loc[k_row,0]
    #                 #     timestr=timestr.replace('?','')
    #                 #     timestr=timestr.replace('.','')
    #                 #     df.loc[k_row,0]=timestr
    #             try:
    #                 datetime_arr = pd.to_datetime(df["IntDT1"]+" "+df["IntDT"]+" "+df[0],format="%m/%d/%Y %I:%M:%S %p")
    #                 # datetime_arr = pd.to_datetime(df["IntDT1"] + " " + df["IntDT"], format=dateformat, dayfirst=True)
    #                 # try:
    #                 #     datetime_arr[df[df[0] == "PM"].index] = datetime_arr[df[df[0] == "PM"].index] + timedelta(hours=12) 
    #                 # except: pass
    #                 # idx = np.argmin(np.diff(datetime_arr))
    #                 # if np.diff(datetime_arr)[idx].astype("float")<0:
    #                 #     datetime_arr[idx+1:] = np.copy(datetime_arr[idx+1:]+timedelta(hours=12))
    #                 arr = list(datetime_arr.values.astype(float) / 10 ** 9)
    #                 if ref_date and abs(arr[0] - ref_date) > 30*24*60*60:
    #                     arr = list(
    #                         datetime_arr.values.astype(float) / 10 ** 9)
    #                 df["time"] = arr
    #                 return df
    #             except:
    #                 log("Datetime file parse failed")
    #                 raise
    #         if bool([ele for ele in AM_PM if(ele in list(df[0]))])==True:
    #             if "?" in str([ele for ele in AM_PM if(ele in list(df[0]))]):
    #                 df=df.replace({0:{'\?':'','\.':''}},regex=True) # Remove ? and .
    #                 # for k_row in df.index: # Remove ? and .
    #                 #     timestr=df.loc[k_row,0]
    #                 #     timestr=timestr.replace('?','')
    #                 #     timestr=timestr.replace('.','')
    #                 #     df.loc[k_row,0]=timestr
    #             try:
    #                 datetime_arr = pd.to_datetime(df["IntDT"]+" "+df["IntDT1"]+" "+df[0],format="%m/%d/%Y %I:%M:%S %p")
    #                 # datetime_arr = pd.to_datetime(df["IntDT"] + " " + df["IntDT1"], format=dateformat, dayfirst=True)
    #                 # try:
    #                 #     datetime_arr[df[df[0] == "PM"].index] = datetime_arr[df[df[0] == "PM"].index] + timedelta(hours=12) 
    #                 # except: pass
    #                 # idx = np.argmin(np.diff(datetime_arr))
    #                 # if np.diff(datetime_arr)[idx].astype("float")<0: #Negative time due to change of day?
    #                 #     datetime_arr[idx+1:] = np.copy(datetime_arr[idx+1:]+timedelta(hours=12))
    #                 arr = list(datetime_arr.values.astype(float) / 10 ** 9)
    #                 if ref_date and abs(arr[0] - ref_date) > 30*24*60*60:
    #                     arr = list(
    #                         datetime_arr.values.astype(float) / 10 ** 9)
    #                 df["time"] = arr
    #                 return df
    #             except:
    #                 log("Datetime file parse failed")
    #                 raise
    #         else:
    #             del columns[-1]
    #             columns.insert(columns.index("IntDT1")+1, 0)
    #             df.columns = columns
    #             units.insert(columns.index(0), 0) #adjusting units
    #             if "?" in str([ele for ele in AM_PM if(ele in list(df[0]))]):
    #                 df=df.replace({0:{'\?':'','\.':''}},regex=True) # Remove ? and .
    #                 # for k_row in df.index: # Remove ? and .
    #                 #     timestr=df.loc[k_row,0]
    #                 #     timestr=timestr.replace('?','')
    #                 #     timestr=timestr.replace('.','')
    #                 #     df.loc[k_row,0]=timestr
    #             try:
    #                 try:
    #                     datetime_arr = pd.to_datetime(df["IntDT"]+" "+df["IntDT1"]+" "+df[0],format="%m/%d/%Y %I:%M:%S %p")
    #                     #datetime_arr = pd.to_datetime(df["IntDT"] + " " + df["IntDT1"], format=dateformat, dayfirst=True)
    #                 except:
    #                     datetime_arr = pd.to_datetime(df["IntDT"]+" "+df["IntDT1"]+" "+df[0],format="%d-%b-%y %I:%M:%S %p")
    #                     # datetime_arr = pd.to_datetime(df["IntDT"] + " " + df["IntDT1"], format="%d-%b-%y %H:%M:%S",
    #                                                   # dayfirst=True)
    #                 # try:
    #                 #     datetime_arr[df[df[0] == "PM"].index] = datetime_arr[df[df[0] == "PM"].index] + timedelta(hours=12) 
    #                 # except: pass
    #                 # idx = np.argmin(np.diff(datetime_arr))
    #                 # if np.diff(datetime_arr)[idx].astype("float")<0:
    #                 #     datetime_arr[idx+1:] = np.copy(datetime_arr[idx+1:]+timedelta(hours=12))
    #                 arr = list(datetime_arr.values.astype(float) / 10 ** 9)
    #                 if ref_date and abs(arr[0] - ref_date) > 30*24*60*60:
    #                     arr = list(
    #                         datetime_arr.values.astype(float) / 10 ** 9)
    #                 df["time"] = arr
    #                 return df
    #             except:
    #                 log("Datetime file parse failed")
    #                 raise              
        
    # else: 
    #     if "IntDT" in columns and "IntDT1" in columns:
    #         try:
    #             arr = list(pd.to_datetime(df["IntDT"] + " " + df["IntDT1"], dayfirst=True).values.astype(float) / 10 ** 9)
    #             if ref_date and abs(arr[0] - ref_date) > 30*24*60*60:
    #                 arr = list(pd.to_datetime(df["IntDT"] + " " + df["IntDT1"], dayfirst=False).values.astype(float) / 10 ** 9)
    #             df["time"] = arr
    #             return df
    #         except:
    #             log("Datetime file parse failed")
    #             raise    
    #     elif "IntD" in columns and "IntT" in columns:
    #         try:
    #             arr = list(pd.to_datetime(df["IntD"] + " " + df["IntT"], dayfirst=True).values.astype(float) / 10 ** 9)
    #             if ref_date and abs(arr[0] - ref_date) > 30*24*60*60:
    #                 arr = list(pd.to_datetime(df["IntD"] + " " + df["IntT"], dayfirst=False).values.astype(float) / 10 ** 9)
    #             df["time"] = arr
    #             return df
    #         except:
    #             log("Datetime file parse failed")
    #             raise
    #     elif "IntD" in columns and "IntD1" in columns:
    #         try:
    #             datetime_arr = pd.to_datetime(df["IntD"] + " " + df["IntD1"], format="%H:%M:%S %m/%d/%Y").values.astype(float) / 10 ** 9
    #             df["time"] = datetime_arr
    #             return df
    #         except:
    #             log("Datetime file parse failed")
    #             raise
    #     elif "IntT" in columns and "IntT1" in columns:
    #         try:
    #             datetime_arr = pd.to_datetime(df["IntT"] + " " + df["IntT1"], format="%H:%M:%S %m/%d/%Y").values.astype(float) / 10 ** 9
    #             df["time"] = datetime_arr
    #             return df
    #         except:
    #             log("Datetime file parse failed")
    #             raise
    #     else:
    #         raise ValueError("Cannot process unrecognised file.")
    

    

def parse_chl(df, name, columns, units):
    # if units == "g/l" or units == "g/L":
    #     try:
    #         log("Changed Chl unit")
    #         return list(df[name] * 1000000)
    #     except:
    #         return [-999.] * len(df)
        
    # else:
    #     return [-999.] * len(df)
    indchl=np.where([col=="Chl_A" for col in columns])[0]
    if len(indchl)==1 and (units[indchl[0]]=="g/l" or units[indchl[0]]=="g/L" or units[indchl[0]]=="?g/L"):
        return list(df[name].values)
    else:
        print("Wrong units")
    
        breakpoint()

def qa_std_moving(variable, xdata=np.array([]), window_size=15, factor=3, prior_flags=False, method="mean", limit=None):
    """
    Indicate outliers based on the deviation from a moving average (mean) or a moving median.
    Parameters:
        variable (np.array): Data array to which to apply the quality assurance
        xdata (np.array): x-values used to resample the data (not used)
        window_size (np.int): window size of data (number of samples)
        factor (int): number n such that deviations higher than n*std are considered as outliers (used if limit is None)
        prior_flags (np.array): An array of bools where True means non-trusted data
        method (str): "mean" (moving mean, default, previous behaviour) or "median" (moving median)
        limit (float): fixed deviation limit in the units of the variable; if None, factor*std of the deviations is used
    Returns:
        flags (np.array): An array of bools where True means non-trusted data for this outlier dectection
    """
    if isinstance(prior_flags,np.ndarray): # Boolean array provided
        flags = prior_flags
    else: # No boolean array provided
        flags=np.full(variable.shape,False)

    ok=np.isfinite(variable) # NaN values are skipped (one NaN would otherwise switch the filter off)
    if ok.sum() < window_size:
        print("ERROR! Window size is larger than array length.")
    else:
        x=variable[ok]
        if method=="median":
            movmean=median_filter(x,size=window_size,mode="nearest")
        else:
            movmean=uniform_filter1d(x,size=window_size)
        noise_data=abs(x-movmean)
        if limit is None:
            threshold=factor*np.std(noise_data)
        else:
            threshold=limit
        mask_std=np.zeros(variable.shape,bool)
        mask_std[ok]=noise_data>threshold
        flags=np.logical_or(flags,mask_std)
    return flags

def get_nc_data(nc):
    """
    Get the data from a netCDF file.
    Inputs:
        nc: netCDF object
    Outputs:
        data_nc (dictionary): data for each variable of the netCDF file.
    """
    
    varnames=list(nc.variables)
    data_nc=dict()
    
    for key in varnames:
        data_nc[key]=nc.variables[key][:].data
    return data_nc

# def select_files(dirname,messagestr="Select CTD files to process",filetypes=(("All files", "*.*"),)):
#     """
#     Open a file dialog to select multiple files.
#     Inputs:
#         dirname (str): directory to start the file dialog in.
#         messagestr (str): message to display in the file dialog.
#         filetypes (tuple): file types to display in the dialog.
#         Outputs:
#             filenames (list): list of selected file names.
#     """
#     root = tk.Tk()
#     root.withdraw()  # Hide the main Tk window
#     files = filedialog.askopenfilenames(initialdir=dirname,title=messagestr, filetypes=filetypes)

#     # # If no files were selected, use all files in the directory
#     # if not files:
#     #     files = [
#     #         os.path.join(dirname, f)
#     #         for f in os.listdir(dirname)
#     #         if os.path.isfile(os.path.join(dirname, f))
#     #     ]

#     # Extract only the filenames
#     filenames = [os.path.basename(f) for f in files]

#     return filenames

# upgraded function for selecting files: windows and linux
def select_files(dirname,
                 messagestr="Select CTD files to process",
                 filetypes=(("All files", "*.*"),)):

    root = tk.Tk()
    root.withdraw()

    # Initial directory
    current_dir = os.path.abspath(dirname)

    # Selection window
    window = tk.Toplevel(root)
    window.title(messagestr)
    window.geometry("700x500")

    # Display current directory
    directory_var = tk.StringVar(value=current_dir)

    directory_frame = tk.Frame(window)
    directory_frame.pack(
        fill=tk.X,
        padx=10,
        pady=(10, 0)
    )

    tk.Label(
        directory_frame,
        text="Current directory:"
    ).pack(side=tk.LEFT)

    tk.Label(
        directory_frame,
        textvariable=directory_var,
        anchor="w"
    ).pack(side=tk.LEFT, padx=5, fill=tk.X, expand=True)

    # File selection list
    listbox = tk.Listbox(
        window,
        selectmode=tk.EXTENDED
    )

    listbox.pack(
        fill=tk.BOTH,
        expand=True,
        padx=10,
        pady=10
    )

    # Load files from selected directory
    def load_files(directory):

        nonlocal current_dir

        current_dir = directory
        directory_var.set(current_dir)

        listbox.delete(0, tk.END)

        filenames = [
            f for f in os.listdir(current_dir)
            if os.path.isfile(os.path.join(current_dir, f))
        ]

        filenames.sort()

        for filename in filenames:
            listbox.insert(tk.END, filename)

    # Browse another directory
    def browse_directory():

        directory = filedialog.askdirectory(
            initialdir=current_dir,
            title="Select directory",
            parent=window
        )

        if directory:
            load_files(directory)

    # Load initial directory
    load_files(current_dir)

    # Ctrl+A
    def select_all(event=None):
        listbox.select_set(0, tk.END)
        return "break"

    listbox.bind("<Control-a>", select_all)

    # Buttons
    button_frame = tk.Frame(window)
    button_frame.pack(
        fill=tk.X,
        padx=10,
        pady=(0, 10)
    )

    tk.Button(
        button_frame,
        text="Browse directory",
        command=browse_directory
    ).pack(side=tk.LEFT)

    tk.Button(
        button_frame,
        text="Select all",
        command=select_all
    ).pack(side=tk.LEFT, padx=5)

    def select():

        selected = [
            listbox.get(i)
            for i in listbox.curselection()
        ]

        window.selected_files = selected
        window.destroy()

    def cancel():

        window.selected_files = []
        window.destroy()

    tk.Button(
        button_frame,
        text="Cancel",
        command=cancel
    ).pack(side=tk.RIGHT, padx=5)

    tk.Button(
        button_frame,
        text="Open",
        command=select
    ).pack(side=tk.RIGHT)

    root.wait_window(window)

    selected_files = getattr(
        window,
        "selected_files",
        []
    )

    root.destroy()

    return selected_files

def select_processing_options(process_REMA=True, process_KW=True,process_L0toL2=True,process_L2toL3=True,save_csv=True,show_output=False):
    """
    Open a dialog to select processing options.
    Inputs: 
        process_REMA (bool): whether to process REMA data. Default is True.
        process_KW (bool): whether to process KW data. Default is True.
        process_L0toL2 (bool): whether to process Level 0 → Level 2. Default is True.
        process_L2toL3 (bool): whether to process Level 2 → Level 3. Default is True. 
        save_csv (bool): whether to save CSV files. Default is True.
        show_output (bool): whether to show output (logs). Default is False.
        
    Outputs:
        options (dict): dictionary with the selected options.
    """
    root = tk.Tk() # Create the main window
    root.title("Processing options") # Set the window title
    root.geometry("500x200") # Set the window size

    vars_ = {
        "process_REMA": tk.BooleanVar(value=process_REMA),
        "process_KW": tk.BooleanVar(value=process_KW),
        "process_L0toL2": tk.BooleanVar(value=process_L0toL2),
        "process_L2toL3": tk.BooleanVar(value=process_L2toL3), 
        "save_csv": tk.BooleanVar(value=save_csv),
        "show_output": tk.BooleanVar(value=show_output),
    } # Create BooleanVars for each option

    # If user closes the window → STOP SCRIPT
    def on_close():
        root.destroy()
        sys.exit(0)

    root.protocol("WM_DELETE_WINDOW", on_close)

    # Create checkbuttons for each option
    # Horizontal frame for data type checkboxes
    frame_data = ttk.Frame(root)
    frame_data.pack(anchor="w", padx=10, pady=5)
    ttk.Label(frame_data, text="Data type:").pack(side="left")
    ttk.Checkbutton(frame_data, text="REMA", variable=vars_["process_REMA"]).pack(side="left", padx=5)
    ttk.Checkbutton(frame_data, text="Kivuwatt", variable=vars_["process_KW"]).pack(side="left", padx=5)

    frame_data2 = ttk.Frame(root)
    frame_data2.pack(anchor="w", padx=10, pady=5)
    ttk.Label(frame_data2, text="Processing level:").pack(side="left")
    ttk.Checkbutton(frame_data2, text="Level 0 → Level 2", variable=vars_["process_L0toL2"]).pack(side="left", padx=5)
    ttk.Checkbutton(frame_data2, text="Level 2 → Level 3", variable=vars_["process_L2toL3"]).pack(side="left", padx=5)

    # Vertical options
    ttk.Checkbutton(root, text="Save CSV files in addition to netCDF files", variable=vars_["save_csv"]).pack(anchor="w", padx=10, pady=5)
    ttk.Checkbutton(root, text="Show output in the terminal", variable=vars_["show_output"]).pack(anchor="w", padx=10, pady=5)

    # Create OK button to close the dialog
    def validate():
        root.quit()
        root.destroy()

    
    ttk.Button(root, text="OK", command=validate).pack(pady=10) # Create OK button

    root.mainloop() # Start the Tkinter event loop

    return {k: v.get() for k, v in vars_.items()}

    #%%############################################################################   
def read_netCDF(pathname):
    """Function read_netCDF

    Read a netCDF file with the netCDF4 package and convert it to a dictionary.

    Inputs:
    ----------
    pathname (string): netCDF filename with path included
    
        
    Outputs:
    ----------
    nc_data (dictionary): dataset as a dictionary of numpy arrays
    nc_genatt (dictionary): general attributes
    nc_varatt (dictionary): variable attributes
    nc_dim (dictionary): variable dimensions
    """
    
    with netCDF4.Dataset(pathname, 'r') as nc_obj:
        nc_data, nc_genatt, nc_varatt, nc_dim=netCDF2dict(nc_obj)

    
    return nc_data, nc_genatt, nc_varatt, nc_dim

#%%############################################################################
def netCDF2dict(nc):
    """Function netCDF2dict

    Converts a netCDF object to a dictionary
    
    """
    nc_data=dict()
    nc_genatt=dict()
    nc_varatt=dict()
    nc_dim=dict()

    for key,value in nc.variables.items():
        if value.dtype==np.float64:
            nc_data[key]=value[:].data
        else:
            nc_data[key]=value[:]
        nc_varatt[key]=dict()
        nc_varatt[key]["var_name"]=key
        for att in value.ncattrs():     
            nc_varatt[key][att]=getattr(value,att)
        nc_varatt[key]["dim"]=value.dimensions
            
    for dim_name in nc.dimensions.keys():
        nc_dim[dim_name]={"dim_name":nc.dimensions[dim_name].name,"dim_size":nc.dimensions[dim_name].size}
            

    for att in nc.ncattrs():
        nc_genatt[att]=getattr(nc,att)

                
    return nc_data, nc_genatt, nc_varatt, nc_dim

#%%############################################################################
def ncdicts_to_xarray(nc_data, nc_genatt, nc_varatt, nc_dim):
    """
    Convert netCDF dictionaries (from netCDF2dict) to an xarray.Dataset
    equivalent to xr.open_dataset()
    """

    data_vars = {}
    coords = {}

    # Loop over all variables
    for var_name, data in nc_data.items():
        var_info = nc_varatt[var_name]
        dims = var_info["dim"]

        # Variable attributes (exclude internal keys)
        attrs = {
            k: v for k, v in var_info.items()
            if k not in ["var_name", "dim"]
        }

        # Coordinate variable if its name matches a dimension
        if len(dims) == 1 and dims[0] == var_name:
            coords[var_name] = (dims, data, attrs)
        else:
            data_vars[var_name] = (dims, data, attrs)

    # Create dataset
    ds = xr.Dataset(
        data_vars=data_vars,
        coords=coords,
        attrs=nc_genatt
    )

    return ds
#%%############################################################################
def read_netCDF_xr(pathname):
    """Function read_netCDF_xr

    Read a netCDF file as an xarray by converting it to dictionaries first, working for relative or absolute paths without non-ASCII characters 

    Inputs:
    ----------
    pathname (string): netCDF filename with path included
        
    Outputs:
    ----------
    data_xr (xarray dataset): netCDF data as an xarray
    
    """
    
    nc_data, nc_genatt, nc_varatt, nc_dim = read_netCDF(pathname)

    data_xr = ncdicts_to_xarray(nc_data, nc_genatt, nc_varatt, nc_dim)
    
    return data_xr
