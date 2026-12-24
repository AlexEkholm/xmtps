#!/usr/bin/python3
#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""Aggregate per-dive JSON files into per-float JSON files, plots and an HTML index page.

Reads the per-dive JSON files written by xmtps-list2json.py (jsonpickle-encoded Dive objects from
FloatClasses.py; files whose json_vers differs from JSON_VERSION are ignored), groups the dives by
float (WHOI id) and, for each float:

    1. aggregates the dives into pandas DataFrames (ascent, descent, drift, profile, pump, surface,
       GPS, SBD, wave, engineering, mission parameters, ...) and derives profile positions,
       composite Iridium positions, submerged and surface displacements, cycle timings and a
       summary (AggregateDiveData);
    2. writes the aggregate JSON files to <output>/<id>/, e.g. <id>_summary.json,
       <id>_profile.json, <id>_profile_position.json, <id>_mission.json,
       <id>_engineering_data.json and <id>_gps.json (WriteAggregateJsonFiles; DataFrames in
       pandas 'split' orientation, the summary jsonpickle-encoded);
    3. if a plot directory is given (-p), writes the Plotly plots of each plot group in
       PLOT_WRITERS to <plots>/<id>/ as <id>_<plot>.html, <id>_<plot>.png,
       <id>_<plot>_small.png and <id>_<plot>_thumb.png, and an index.html page linking them
       (WritePlotFiles, WritePlotImageFiles, WriteHtmlFile).

Paths on the command line may be directories (ProcessDirectory; with -r also their
subdirectories) or single JSON files (ProcessJsonListingFile). Only files matching an -i regex are
read. A directory is skipped when it holds a .lastprocessed file and none of its included files
has a modification time newer than the time stored in it (-f processes it regardless). The new
.lastprocessed files are written only after all aggregate and plot files have been written
(WriteLastProcessedFiles), so a run that is interrupted or halted on an error is retried on the
next run. Errors are logged and processing continues, unless -H (--halt-on-error) is given.

Example (as run in production):

    xmtps-aggregate-json.py -v -i"/data1/alamo/data/json/[0-9]+/dives/[0-9]+_-?[0-9]+.json"
        -o/data1/alamo/data/json -p/data1/alamo/data/plots2 /data1/alamo/data/json/<id>/dives

Author: aekholm (created 2022-04-07)
"""

import warnings
warnings.simplefilter(action='ignore', category=FutureWarning)
warnings.filterwarnings(action='ignore', message='Cannot close a netcdf_file opened with mmap=True')
warnings.filterwarnings(action='ignore', message='The kopts argument is ignored if using a server')


import argparse
#from colour import Color
import colorsys
import gc
import datetime
import dateutil
# import json
import jsonpickle
import logging
import math
import numpy as np
import os
import pandas as pd
from PIL import Image
# import plotly.express as px
import plotly.colors
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import plotly.io as pio
# import pygmt
# import pprint
import re
import threading
import time
# import time
from scipy import interpolate
from yattag import Doc 

# local
from FloatClasses import DateTime, Dive, File, Float, Gps, CompositePosition, PositionVector, Sbd
from FloatClasses import FieldResetDives, ReadLaunchTimes, WaveQcFlag, WaveQcSort, WaveQcWorst, WAVE_QC_REJECT
from FloatClasses import StartupSessions
from EnergyModel import (ENERGY_COMPONENTS, ENERGY_PIE_ONLY, ENERGY_SECONDS_PER_YEAR, ENERGY_USABLE_FRACTION,
                         ENERGY_CONTROLLER_UNCERTAINTY, ENERGY_REMAINING_RECENT_DIVES,
                         ENERGY_VOLTAGE_FALL_FRACTION, PumpVoltageFallDive, RemainingCycles)
from geographiclib.geodesic import Geodesic
from PageStatus import WriteFooterImage, WriteStatusFooter

# Set library options

if int(pd.__version__.split('.')[0]) < 3:
    pd.options.mode.chained_assignment = None  # default='warn'; the option is deprecated since pandas 3 (copy-on-write)

pio.renderers.default = "browser"

"""
Static configuration:
"""

CPOS_SPAN_SECONDS = 3600
# Largest (GPS-calibrated) composite Iridium CEP used for a dive's profile position when the dive
# has no GPS fix; 2 km gives a position to about half of the deployed dives without one
CPOS_MAX_CEP_KM = 2.0
# A GPS fix that puts the float more than this far from the surfacings before and after it, over
# the time submerged between them, is rejected (RejectGpsSubmergedSpeed)
GPS_MAX_SUBMERGED_SPEED_MPS = 2.0

JSON_VERSION = "0.11"

# NOAA ETOPO 2022 60" surface elevation, converted to classic netCDF for scipy (see README)
BATHYMETRY_FILE = '/data1/etopo2022/ETOPO_2022_v1_60s_N90W180_surface_classic.nc'

# Float metadata directory (--meta): the launch time of each float, used to tell the startup
# messages of a reset in the field from the real startup (FieldResetDives), and as the earliest
# deployment. Read once into launch_times (serial -> (epoch, status)).
META_DIR = '/data1/alamo/meta/dac'

# A deployment message is at most this long before the metadata launch time (estimated launch
# times are rounded to the day).
DEPLOYMENT_BEFORE_LAUNCH_S = 86400

launch_times = {}

bathymetry = None

# Browser tabs Kaleido renders PNG images in at once (--image-tabs). The plot service runs up to
# 8 floats at a time on argus (16 cores); 4 tabs rendered a batch 3.2x faster than 1 there.
IMAGE_EXPORT_TABS = 4

# Watchdog on the PNG export (--image-timeout): a Kaleido call may wait on its headless Chrome
# forever (seen on 9044, 9045, 9207, 9304 and 11558, 2026-11-06, each fine when rerun), so a call
# that takes longer than IMAGE_EXPORT_TIMEOUT_S plus IMAGE_EXPORT_TIMEOUT_PER_IMAGE_S an image
# counts as hung: its Chrome is killed and a new browser started. A batch normally takes well
# under a second an image. After IMAGE_EXPORT_MAX_RESTARTS restarts the rest of the images fail.
IMAGE_EXPORT_TIMEOUT_S = 120
IMAGE_EXPORT_TIMEOUT_PER_IMAGE_S = 10
IMAGE_EXPORT_MAX_RESTARTS = 3

def OpenBathymetry():
    """Open the bathymetry file once and return the cached grid dict, or False if it can't be read.

    Reads the classic netCDF ETOPO file named by the global args.bathymetry (-b; ETOPO 2022, with
    lon/lat/z, or ETOPO2v2c, with x/y/z) and caches the open dataset, its coordinates and the
    grid's name for plot labels in the global bathymetry. A failure is logged once and cached as
    False.
    """
    global bathymetry
    if bathymetry is None:
        try:
            from scipy.io import netcdf_file
            nc = netcdf_file(args.bathymetry, mmap = True)
            xname, yname = ('lon', 'lat') if 'lon' in nc.variables else ('x', 'y')
            fname = os.path.basename(args.bathymetry)
            bathymetry = dict(nc = nc, x = np.array(nc.variables[xname][:], dtype = np.double),
                              y = np.array(nc.variables[yname][:], dtype = np.double), z = nc.variables['z'],
                              name = 'ETOPO 2022' if '2022' in fname else 'ETOPO2' if 'ETOPO2' in fname else fname)
        except Exception as e:
            logger.warning('Failed to read bathymetry file {}: {}'.format(args.bathymetry, e))
            bathymetry = False
    return bathymetry

def BathymetryGrid(lon0, lon1, lat0, lat1, max_cells=None):
    """Return (lon, lat, elevation) of the bathymetry grid cells in a region, or None.

    lon0 < lon1 may extend past +-180 (a region across the dateline): the columns wrap, and the
    returned longitudes increase continuously. lat is clamped to the grid. With max_cells, only
    every step-th row and column is read, step being the smallest that leaves at most about
    max_cells a side, so a large region is never read at full resolution. The arrays are native
    float64 (the netCDF data are big-endian); elevation is in m, positive up, shape
    (len(lat), len(lon)). None if the bathymetry file can't be read or the region is empty.
    """
    b = OpenBathymetry()
    if not b:
        return None
    x, y = b['x'], b['y']
    dx = (x[-1] - x[0]) / (len(x) - 1)
    iy = np.where((y >= lat0) & (y <= lat1))[0]
    ix = np.arange(int(np.ceil((lon0 - x[0]) / dx)), int(np.floor((lon1 - x[0]) / dx)) + 1)
    if len(iy) < 2 or len(ix) < 2:
        return None
    step = max(1, int(np.ceil(max(len(ix), len(iy)) / max_cells))) if max_cells else 1
    iy, ix = iy[::step], ix[::step]
    if len(iy) < 2 or len(ix) < 2:
        return None
    lon = x[0] + ix * dx
    ix = np.mod(ix, len(x))
    # Runs of columns step apart (one, or two across the dateline), each read as a strided slice
    breaks = np.where(np.diff(ix) != step)[0] + 1
    z = np.hstack([np.array(b['z'][iy[0]:iy[-1] + 1:step, run[0]:run[-1] + 1:step], dtype = np.float64)
                   for run in np.split(ix, breaks)])
    return lon.astype(np.float64), y[iy].astype(np.float64), z

def BathymetryPressure(lat, lon):
    """Return the seafloor pressure (dBar) from ETOPO at each position, NaN on land.

    Reads the classic netCDF ETOPO file named by the global args.bathymetry (-b; ETOPO 2022, with
    lon/lat/z, or ETOPO2v2c, with x/y/z) on the first call and caches the open dataset, with the
    grid's name for plot labels, in the global bathymetry; a failure to read it is logged once and
    cached too, so this and all later calls return None. Interpolates the elevation bilinearly
    between the four surrounding grid cell centers (longitude wraps at the dateline; latitude is
    clamped to the grid) and converts depth to pressure with Saunders (1981).

    Args:
        lat: Latitudes in degrees north (scalar or array-like).
        lon: Longitudes in degrees east (scalar or array-like, any 360-degree range).

    Returns:
        A NumPy array of seafloor pressures in dBar, NaN where the interpolated elevation is at or
        above sea level, or None if the bathymetry file can't be read.
    """
    if not OpenBathymetry():
        return None
    x, y = bathymetry['x'], bathymetry['y']
    lat, lon = np.asarray(lat, dtype = np.double), np.asarray(lon, dtype = np.double)
    # Grid spacing from the full span: the coordinates are float32, so neighboring cells
    # differ by up to 1e-6 degrees, which over the grid adds up to a third of a cell.
    fx = (lon - x[0]) / ((x[-1] - x[0]) / (len(x) - 1))
    fy = np.clip((lat - y[0]) / ((y[-1] - y[0]) / (len(y) - 1)), 0, len(y) - 1)
    ix0 = np.floor(fx).astype(int)
    iy0 = np.minimum(np.floor(fy).astype(int), len(y) - 2)
    wx, wy = fx - ix0, fy - iy0
    ix0, ix1 = np.mod(ix0, len(x)), np.mod(ix0 + 1, len(x))
    z = lambda iy, ix: np.array(bathymetry['z'][iy, ix], dtype = np.double)
    depth = -((1 - wy) * ((1 - wx) * z(iy0, ix0) + wx * z(iy0, ix1))
              + wy * ((1 - wx) * z(iy0 + 1, ix0) + wx * z(iy0 + 1, ix1)))
    depth[depth <= 0] = np.nan
    c1 = (5.92 + 5.25 * np.sin(np.radians(lat)) ** 2) * 1e-3
    return ((1 - c1) - np.sqrt((1 - c1) ** 2 - 8.84e-6 * depth)) / 4.42e-6

opts = dict(
    fig = dict(
        height = 900, 
        width  = 900,
        html_height = 900, 
        html_width  = 900, 
        small_height = 415,
        small_width  = 390,
        margin=dict(l=15,r=15,b=15,t=40,pad=0)
        ),
    fig2 = dict(
        height = 900, 
        width  = 900,
        html_height = None, 
        html_width  = None, 
        small_height = 415,
        small_width  = 390,
        margin=dict(l=15,r=15,b=15,t=40,pad=0)
        ),
    figWide = dict(
        height = 900, 
        width  = 1600, 
        html_height = None, 
        html_width  = None, 
        small_height = 415,
        small_width  = 780,
        margin=dict(l=15,r=15,b=15,t=40,pad=0)
        ),    
    figWideS = dict(
        height = 900, 
        width  = 1600, 
        html_height = None, 
        html_width  = None, 
        small_height = 315,
        small_width  = 780,
        margin=dict(l=15,r=15,b=15,t=40,pad=0)
        ),
    figWideXS = dict(
        height = 900,
        width  = 1600,
        html_height = None,
        html_width  = None,
        small_height = 215,
        small_width  = 780,
        margin=dict(l=15,r=15,b=15,t=40,pad=0)
        ),
    figWideBar = dict(             # one horizontal stacked bar of shares (ShareBarFigure)
        height = 300,
        width  = 1600,
        html_height = None,
        html_width  = None,
        small_height = 115,
        small_width  = 780,
        margin=dict(l=15,r=15,b=15,t=40,pad=0)
        ),
    figWideL = dict(
        height = 900, 
        width  = 1600, 
        html_height = None, 
        html_width  = None, 
        small_height = 515,
        small_width  = 780,
        margin=dict(l=15,r=15,b=15,t=40,pad=0)
        ),
    figWideXL = dict(
        height = 900,
        width  = 1600, 
        html_height = None, 
        html_width  = None, 
        small_height = 615,
        small_width  = 780,
        margin=dict(l=15,r=15,b=15,t=40,pad=0)
        ),
    figWideXXL = dict(
        height = 900,
        width  = 1600, 
        html_height = None, 
        html_width  = None, 
        small_height = 715,
        small_width  = 780,
        margin=dict(l=15,r=15,b=15,t=40,pad=0)
        ),
    figThumb = dict(
        height = 9999,
        width  = 150, 
        ),
    )

"""
Global Variables:
"""

float_map = {}

float_aggregate_map = {}

lastprocessed_pending = []

# PNG images waiting to be written: one entry per figure (WritePlotImageFiles, FlushImageQueue)
image_queue = []

"""
Function Definitions:
"""

# Fill values of the listing, by aggregate DataFrame and column (regular expression, matched in
# order, the first match applies): (frame, column regex, fill values). The decoder lists a value it
# could not decode or that is out of range with the fill value of its type and scale: -9.999 for
# pressures, temperatures and salinities, -9.99 for vacuums and rates, -99999 for counts, and the
# all-ones raw value for unsigned fields (65535 = 0xFFFF and its scaled forms 6553.5, 655.35 and
# 65.535; 4294967295 = 0xFFFFFFFF; 255 = 0xFF) or -32768 for signed ones. Each value is only listed
# for the columns where it cannot be a real value: a profile pressure of 655.35 dBar or a time
# offset of 6553.5 s are real and are kept, and the mission table is not filtered at all (its
# 65535s mark an unset configuration, which its readers check for).
U16_FILLS = (65535, 6553.5, 655.35, 65.535)
FILL_VALUES = [
    ('ascent|descent|drift|profile|pump|surface', r'pres|temp|saln|tcnd|saln_corr|pres_corr', (-9.999,)),
    ('ascent|descent',              r'rate',                    (-9.99,)),
    ('pump',                        r'vac',                     (-9.99, 655.35)),
    ('pump',                        r'time',                    (65535,)),
    ('engineering',                 r'.*_vac[01]',              (-9.99, 655.35)),
    ('engineering_data',            r'.*\.vac[01]|.*_inhg',     (-9.99, 655.35)),
    ('engineering_data',            r'.*_(dbar|degc|psu)|.*\.test_temp', (-9.999,)),
    ('engineering_data',            r'.*_counts',               (-99999,)),
    ('engineering_data',            r'(?!dive$).*',             U16_FILLS + (4294967295, -32768, -99999, -9.999, -9.99)),
    ('gps',                         r'snr_(min|avg|max)',       (255,)),
    ('gps|sbd',                     r'cep_km',                  (999999,)),
    ('wave_spectra',                r'freq',                    (-99.0,)),
    ('wave_spectra',                r'.*_g',                    (-1000.0, -999.99999)),
    ('wave_spectra',                r'Szz|Syy|Sxx|Cxy|Qzx|Qzy', (-9.99, -9.999)),
    ]

def RemoveFillValues(float_id, float_aggregate_data):
    """Replace the listing fill values in a float's aggregate DataFrames with NaN.

    Applies FILL_VALUES to the DataFrames in float_aggregate_data in place: in each numeric
    column, cells equal to one of the column's fill values (within 1e-6) become NaN. Other
    columns, other values and string columns are left alone. Called once the per-dive data is
    aggregated, so no plot, derived table or aggregate JSON file sees a fill value.
    """

    for key, df in float_aggregate_data.items():
        if not isinstance(df, pd.DataFrame) or len(df) < 1:
            continue
        rules = [(re.compile(c), v) for f, c, v in FILL_VALUES if re.fullmatch(f, key)]
        if not rules:
            continue
        for col in df.columns:
            fills = next((v for c, v in rules if c.fullmatch(col)), None)
            if fills is None or not pd.api.types.is_numeric_dtype(df[col]):
                continue
            mask = np.isclose(df[col].astype(float).values[:, None], np.array(fills, dtype=float)[None, :],
                              rtol=0, atol=1e-6).any(axis=1)
            if mask.any():
                logger.debug('Float {}: {} fill value(s) in {}.{} set to NaN'.format(
                    float_id, int(mask.sum()), key, col))
                if not pd.api.types.is_float_dtype(df[col]):
                    df[col] = df[col].astype(float)
                df.loc[mask, col] = np.nan

def AppendRows(df, df_new):
    """Return df with the rows of df_new appended (index ignored).

    The aggregate DataFrames start empty, with untyped (object) columns. pandas 3 no longer ignores
    empty frames when it chooses the dtypes of a concatenation, so appending to an empty frame would
    leave every column object (and RemoveFillValues would skip them). While df is empty, the result
    takes df_new's dtypes instead.
    """

    if len(df) == 0:
        return df_new.reindex(columns=df.columns.union(df_new.columns, sort=False)).reset_index(drop=True)
    return pd.concat([df, df_new], ignore_index=True)

# CTD energy, from the manufacturers' documentation:
# - Sea-Bird SBE 41CP (hardware reference 41528F, Jul 2011): 22 mA at 12 V with the pump running.
#   A continuous profile stores one scan per second, so 0.264 J a scan. A spot sample (drift,
#   surface) is taken as the 2.5 s fast-pump start of the command reference's 'pumpon', 0.66 J; the
#   manuals do not give a spot sample's pump time.
# - RBR argo3 (datasheet): 24 mJ a sample (4.5 mA at 12 V for 450 ms), profile scan or spot sample
#   alike (no pump).
ENERGY_CTD_SBE_J_PER_SCAN = 0.022 * 12 * 1.0     # 0.264 J
ENERGY_CTD_SBE_J_PER_SAMPLE = 0.022 * 12 * 2.5   # 0.66 J
ENERGY_CTD_RBR_J_PER_SAMPLE = 0.024              # 24 mJ, scan or spot sample
# Iridium and GPS power, from the datasheets of the fitted parts (module terminals; regulator losses
# not counted):
# - Iridium 9602 SBD transceiver (Product Developers Guide rev 5, Table 9): SBD message transfer
#   average 190 mA at 5.0 V, 0.95 W, over the session time below.
# - u-blox NEO-M8N GPS (NEO-M8 data sheet UBX-15031086 R14): acquisition 32 mA at 3.0 V
#   (GPS+GLONASS), 0.096 W, over the time to fix.
# The session timing constants were fitted to the SOLO-II energy plots (WHOI SOLO-II pages on argus).
ENERGY_IRIDIUM_W = 0.190 * 5.0     # 0.95 W while the Iridium modem is in a session
ENERGY_IRIDIUM_SESSION_GAP_S = 1800 # SBD messages further apart start a new session
ENERGY_IRIDIUM_LAST_MSG_S = 10     # added to each session span for its last message
ENERGY_GPS_W = 0.032 * 3.0         # 0.096 W while acquiring a fix (time to fix)
# WIMS wave sensor: typical running power at 15 V (WIMS user manual rev. 3.22, Table 3), for one run
# of about 590 s per dive with wave data (the operators' figure). The power while not sampling is
# negligible and not counted.
ENERGY_WIMS_W = 0.0456             # running
ENERGY_WIMS_RUN_S = 590.0          # run time per dive with wave data
# Rockland Scientific MAPLe microstructure system on the Micro-ALTO floats (shear and FP07
# micro-temperature probes; firmware product byte 0x33, ALTO 11491-11496), powered from the float's
# pack while it logs during the ascent; its files go ashore over Iridium, in the Iridium term. No
# published power: 11491 and 11495, which ran out of battery, bound it to at most about 0.5-0.8 W
# while logging; taken as 0.3 W over each dive's ascent (cycle_timing ascent_duration_s).
ENERGY_MAPLE_W = 0.3
ENERGY_MAPLE_FLOATS = set(range(11491, 11497))
ENERGY_MAPLE_FW_PRODUCT = '33'     # last byte of the mission fwver, e.g. 0x0A060233
# Controller quiescent drain over each dive cycle, for the controller, clock and sensor standby;
# ALAMO and ALTO share the controller. Estimated from the floats that ran out of battery: the usable
# pack energy (5.9 MJ, from the short-lived ALTOs 11491 and 11495) minus the per-dive terms and
# self-discharge, over the lifetime of the long-lived ALTOs. Controller boards built before
# ENERGY_BLUETOOTH_FIX_DATE (VOP11 and early VOP12) leave the Bluetooth module powered (MRV, 2023:
# about 2 mA sleep current), also while the float is off in storage. The long-lived ALTOs with that
# fault give 35 mW in all (32-38 mW in three groups); 11342, the long-lived ALTO with a fixed board,
# about 20 mW. So 20 mW for every float, plus 15 mW for a faulty board over each cycle and over the
# storage before deployment (from the earliest SBD message, the factory test). Not counted for a
# fixed board during storage, when the float is not running.
ENERGY_CONTROLLER_W = 0.020
ENERGY_BLUETOOTH_W = 0.015
ENERGY_BLUETOOTH_FIX_DATE = '2022-07-01'   # boards whose float's first SBD message is before: faulty
ENERGY_BLUETOOTH_FIXED_DEPLOYED = '2024-01-01'   # floats deployed (first positive dive) from then on: fixed
# Floats sent back for a new controller board and new batteries: serial -> refit date. The pack's
# age counts from the first SBD message on or after it, and the board is fixed.
ENERGY_BLUETOOTH_REFIT = { serial: '2023-06-01' for serial in
                           (9255, 9256, 9257, 9289, 9291, 9292, 9293, 9296, 9297, 9299) }
# 9280: first message 2020-09, deployed 2024-03, startup voltage unchanged (15.45 to 15.33-15.40 V);
# with a faulty board's storage drain it would have used 144 % of its pack: taken as refitted when
# it was started up again in December 2022.
ENERGY_BLUETOOTH_REFIT[9280] = '2022-12-01'
# Battery self-discharge: the pack's yearly self-discharge rate times its nominal energy, over the
# battery age. One pack powers every subsystem. The chemistry is told from the median startup (BIT)
# no-load voltage (Tadiran 15.0-15.6 V, Saft about 14.2 V, alkaline about 12-13.5 V), the float
# type from the serial (ALAMO below ENERGY_ALTO_MIN_SERIAL, else ALTO). Alkaline packs have the
# lithium packs' cell count in another configuration. Pack energies, from /data1/lab:
#   ALTO Tadiran   4 x TLP-83121/D (4S x (2 TL-6930 D + HLC-1550)), 32 Ah each to 9 V: 6.7 MJ
#   ALAMO Tadiran  24 TL-6920 C cells (TLP-82121 packs, 4S x (2 TL-6920 + HLC-1550)), PulsesPlus
#                  Li-SO2Cl2, 7.5 Ah x 3.9 V each (distributor data): 2.5 MJ (24 cells like the Saft
#                  ALAMOs)
#   ALAMO Saft     24 x LS 26500, 7.7 Ah x 3.6 V = 27.7 Wh each (datasheet): 2.4 MJ
#   alkaline       same cell size as the lithium cells: ALTO 32 Procell D (PC1300), 15 Ah; ALAMO
#                  24 Procell C (PC1400), 8.5 Ah at 25 mA to 0.8 V (datasheet); 1.5 V
#                  each
ENERGY_PACK_CHEMISTRY = [          # (chemistry, lowest startup voltage, self-discharge per year)
    ('tadiran',  14.6, 0.01),      # datasheet < 1 %/yr at 20 C
    ('saft',     13.8, 0.01),      # datasheet < 1 %/yr at 20 C
    ('alkaline',  0.0, 0.03),      # typical alkaline
    ]
ENERGY_PACK_WH = {                 # (float type, chemistry): nominal pack energy, Wh
    ('alto',  'tadiran'):  6.7e6 / 3600,
    ('alamo', 'tadiran'):  24 * 7.5 * 3.9,
    ('alto',  'saft'):     24 * 7.7 * 3.6,
    ('alamo', 'saft'):     24 * 7.7 * 3.6,
    ('alto',  'alkaline'): 32 * 15.0 * 1.5,
    ('alamo', 'alkaline'): 24 * 8.5 * 1.5,
    }
ENERGY_ALTO_MIN_SERIAL = 10000
# Floats whose startup voltage does not tell their pack: serial -> chemistry. ALTO 11020-11034 have
# ordinary Tadiran packs on VOP11 controller boards, whose power input passes through a diode; the
# float measures the battery after it, about 12.4-13.5 V (MRV 2018: VOP12 boards have "more
# efficient DC-DC conversion (no diode)"). No inline diodes were added to the packs.
ENERGY_PACK_OVERRIDES = { serial: 'tadiran' for serial in range(11020, 11035) }
ENERGY_PACK_OVERRIDES[11017] = 'tadiran'   # about 15.4 V at every startup but the last (13.41 V)
ENERGY_PACK_OVERRIDES[9109] = 'saft'       # 24 x Saft LS 26500 (.meta); startup 13.6-13.7 V reads as alkaline
# No startup voltage received before dive 1; pack from the float's batch:
ENERGY_PACK_OVERRIDES.update({9322: 'tadiran', 9323: 'tadiran',                      # ALAMO RBR, 15.0 V
                              11046: 'tadiran', 11048: 'tadiran', 11058: 'tadiran'})  # ALTO SBE 15.4 V
# Startup voltage reads as alkaline, but the floats used more than an alkaline pack's nominal energy
# before depletion (150-195 %): ALTO SBE 2017-2018, 11.2-12.9 V, Tadiran on VOP11 boards like 11020-11034.
ENERGY_PACK_OVERRIDES.update({serial: 'tadiran' for serial in (10110, 10111, 10112, 10113, 10115, 10116,
                                                              11013, 11015)})   # 10111: 120 %, 11015: 156 %
ENERGY_PACK_OVERRIDES[9032] = 'saft'       # 2014; no usable startup voltage (reads about 10x); batch is Saft
ENERGY_PACK_OVERRIDES[9033] = 'saft'       # startup 13.77 V; used 113 % of an alkaline pack
ENERGY_PACK_OVERRIDES[9062] = 'saft'       # startup 13.2 V, 2014-2016 batch; 138 % of an alkaline pack
# ALAMO 9179, 9181, 9207: startup 11.4-11.9 V, but used 131-135 % of an alkaline (C-cell) pack:
# taken as Tadiran read through a VOP11 board's diode, like ALTO 11020-11034.
ENERGY_PACK_OVERRIDES.update({9179: 'tadiran', 9181: 'tadiran', 9207: 'tadiran'})
# ENERGY_SECONDS_PER_YEAR, the remaining-cycles and falling-pump-voltage constants: EnergyModel
# Blues from the deepest (0) to the shallowest (1) value, light blue at the surface: the depth
# colors of the Profile Positions and Bathymetry plot and the pressure colors of the stacked pump
# plots. Their color bars both put the shallowest value at the top.
DEPTH_BLUES = [[0.0, 'rgb(8,38,90)'], [0.2, 'rgb(8,81,156)'], [0.45, 'rgb(66,146,198)'],
               [0.75, 'rgb(158,202,225)'], [1.0, 'rgb(222,235,247)']]
# The float page (WriteHtmlFile), its sections in order. Each has
#   anchor    the id of its heading and of its navigation link
#   title     the heading and the link's text (None: no heading, the plots at the top of the page)
#   level     2: a section (h2); 3: a subsection (h3), indented in the navigation
#   data      the aggregate whose absence the section reports ('No ... data.'), or None
#   show      'always'; 'data' (only when the aggregate has data); 'figs' (only when one of its
#             plots exists); 'sub' (a heading only, shown when one of the following subsections is)
#   rows      the plots, one list per row (small images side by side)
#   fallback  plots shown in place of a missing one
# Science data first, through one dive cycle, then the engineering data by subsystem. The figure
# files table comes after the last section.
FLOAT_PAGE_SECTIONS = [
    dict(anchor = 'top', title = None, level = 2, data = None, show = 'always', rows = [
        ['position_globe', 'position'],
        ['displacement_submerged_velocity', 'displacement_surface_velocity'],
        ['trajectory'],
        ['cycle_timing'],
        ], fallback = {'position': 'position_geo'}),
    dict(anchor = 'prof', title = 'Profile Data', level = 2, data = 'profile', show = 'always', rows = [
        ['profile_temp', 'profile_saln'],
        ['profile_ts', 'profile_sigma0'],
        ['profile_contour_temp'],
        ['profile_contour_saln'],
        ['profile_contour_sigma0'],
        ['profile_num_bins'],
        ['microstructure_profile'],            # Micro-ALTO floats
        ['microstructure_shear_spectra'],
        ]),
    dict(anchor = 'wave', title = 'Wave Data', level = 2, data = 'wave', show = 'data', rows = [
        ['wave_mwm'],
        ['wave_swh'],
        ['wave_period'],
        ['wave_spectra_disp_Szz'],
        ['wave_waterfall_disp_Szz'],
        ['wave_direction_mean'],
        ]),
    dict(anchor = 'descent', title = 'Descent', level = 2, data = 'descent', show = 'always', rows = [
        ['descent', 'descent_rate_v_pres'],
        ['descent_rate_v_time', 'descent_rate_avg'],
        ['descent_sample_count'],
        ]),
    dict(anchor = 'drift', title = 'Drift', level = 2, data = 'drift', show = 'always', rows = [
        ['drift_pres', 'drift_pres_avg'],
        ['drift_temp', 'drift_temp_avg'],
        ['drift_saln', 'drift_saln_avg'],
        ['drift_dens', 'drift_dens_avg'],
        ['drift_sample_count'],
        ]),
    dict(anchor = 'ascent', title = 'Ascent', level = 2, data = 'ascent', show = 'always', rows = [
        ['ascent', 'ascent_rate_v_pres'],
        ['ascent_rate_v_time', 'ascent_rate_avg'],
        ['ascent_sample_count'],
        ]),
    dict(anchor = 'surf', title = 'Surface Data', level = 2, data = 'surface', show = 'always', rows = [
        ['surface_pres', 'surface_pres_avg'],
        ['surface_temp', 'surface_temp_avg'],
        ['surface_sample_count'],
        ]),
    dict(anchor = 'eng', title = 'Engineering Data', level = 2, data = None, show = 'sub', rows = []),
    dict(anchor = 'energy', title = 'Energy and Battery', level = 3, data = None, show = 'figs', rows = [
        ['energy_per_cycle'],
        ['energy_by_component'],
        ['energy_remaining_cycles'],
        ]),
    dict(anchor = 'control', title = 'Buoyancy Control', level = 3, data = None, show = 'figs', rows = [
        ['pump_first_duration'],               # fall pump and seek adjustments
        ['neutral_pump_time', 'neutral_pump_time_fit'],
        ['neutral_pump_time_error'],
        ['buoyancy_descent', 'buoyancy_descent_v_pres'],
        ['buoyancy_descent_avg'],
        ['buoyancy_ascent', 'buoyancy_ascent_v_pres'],
        ['buoyancy_ascent_avg'],
        ]),
    dict(anchor = 'pump', title = 'Oil Pump', level = 3, data = None, show = 'figs', rows = [
        ['pump_pres', 'pump_power_v_pres'],
        ['pump_volt', 'pump_volt_avg'],
        ['pump_curr', 'pump_curr_avg'],
        ['pump_energy', 'pump_energy_v_max_pres'],
        ['pump_time_sum'],
        ['pump_energy_sum'],
        ]),
    dict(anchor = 'air', title = 'Air Pump', level = 3, data = None, show = 'figs', rows = [
        ['air_pump_duration'],
        ['air_pump_pres'],
        ]),
    dict(anchor = 'vac', title = 'Case Vacuum', level = 3, data = None, show = 'figs', rows = [
        ['phase_vac'],
        ['pump_vac', 'pump_vac_avg'],
        ['pump_vac_v_time', 'pump_vac_v_pres'],
        ]),
    dict(anchor = 'sat', title = 'Satcom', level = 3, data = None, show = 'figs', rows = [
        ['satcom'],                                     # GPS and Iridium
        ['position_gps', 'satcom_gps_cno'],
        ['satcom_gps_hdop', 'satcom_gps_nsat'],
        ['satcom_gps_ttf', 'satcom_gps_fix_cep'],
        ['satcom_iridium_fix_cep_avg', 'satcom_sbd_data_size_avg'],
        ['satcom_sbd_count'],
        ['satcom_sbd_data_size'],
        ['satcom_sbd_data_type'],
        ], fallback = {'satcom_gps_cno': 'position_all'}),
    ]
def PumpCurrentInvalid(curr):
    """Return a boolean Series: pump records whose battery current is unusable (<= 0, >= 100 A or
    missing). The pump plots blank curr, power and energy of these records, and EnergyEstimates
    leaves them out, so both use the same records."""
    curr = pd.to_numeric(curr, errors='coerce')
    return (curr <= 0) | (curr >= 100) | curr.isna()

# ENERGY_COMPONENTS and ENERGY_PIE_ONLY: EnergyModel

def WaveSampleRate(wave_data):
    """Return the true accelerometer sample rate of a FloatClasses.Wave, in Hz, or NaN.

    fbase / fdiv from the WVS line when the per-dive JSON has them (list2json from 2026-11-05).
    Otherwise the WVS fsam, halved when the spectra look like those of the every-other-bin firmware
    (whose fsam is doubled): the upper half of raw_Szz_g all zero and the lower half not.
    """

    try:
        fbase, fdiv = getattr(wave_data, 'fbase', -1), getattr(wave_data, 'fdiv', -1)
        if fbase is not None and fdiv is not None and fbase > 0 and fdiv > 0:
            return float(fbase) / float(fdiv)
        fsam = float(wave_data.fsam)
        if not fsam > 0:
            return np.nan
        szz = np.asarray(getattr(wave_data, 'raw_Szz_g', []), dtype=float)
        n = len(szz) // 2
        if n > 0:
            lower, upper = szz[:n], szz[n:]
            if np.all(upper[np.isfinite(upper)] == 0) and np.isfinite(upper).all() and np.nanmax(np.abs(lower)) > 0:
                return fsam / 2
        return fsam
    except Exception:
        return np.nan


# Wave spectra quality checks that need the float's other spectra (WaveQcFloat)
WAVE_QC_HS_RATIO       = 2.5            # hs_jump: Hs / neighbours' median Hs outside [1/x, x] (2.0 until 2026-12-10)
WAVE_QC_HS_RATIO_MINOR = 1.65           # hs_jump_minor: the same, outside [1/x, x]
WAVE_QC_HS_NEIGHBOURS  = 2              # neighbours taken on each side
WAVE_QC_HS_WINDOW_S    = 2 * 86400.0    # neighbours within this time of the spectrum, in s
WAVE_QC_HS_MIN_NEIGHBOURS = 2           # the test runs only with at least this many neighbours
WAVE_QC_HV_BAND        = (0.06, 0.30)   # Hz, band of the H/V ratio
WAVE_QC_HV_MAX         = 2.0            # float_hv: the float's median H/V ratio above this


def WaveQcFloat(df_wave, df_wave_spectra, times):
    """Add the float-level quality checks to the per-spectrum ones of the aggregate wave table and
    set its qc_flag and qc_reasons columns (in place; see FloatClasses.WAVE_QC_REASONS).

    hs_jump (suspect) and hs_jump_minor (probably good): the ratio of the spectrum's Hs (swh) to the
    median Hs of its neighbours is outside [1/2.5, 2.5], or outside [1/1.65, 1.65] but inside
    [1/2.5, 2.5]. The neighbours are up to 2 spectra before and 2 after it, not flagged bad, within
    2 days of its time; the test runs only with at least 2 of them.
    float_hv (suspect), on every spectrum of the float: the median, over the spectra not flagged bad,
    of the H/V ratio (Sxx + Syy) / Szz of the displacement spectra summed over 0.06 to 0.30 Hz
    exceeds 2.
    The flag is the worst of the dive's own flag (from the per-dive file, which includes a level
    set by hand, reason manual) and the levels of these reasons; spectra the dive flags bad,
    by hand or not, are not neighbours.

    Args:
        df_wave: the float's 'wave' table (dive, swh, qc_flag, qc_reasons, ...), one row per dive.
        df_wave_spectra: the float's 'wave_spectra' table (dive, freq, Szz, Sxx, Syy, ...).
        times: dive -> time of the spectrum (epoch seconds, NaN if unknown).
    """
    if df_wave is None or len(df_wave) < 1:
        return
    n = len(df_wave)
    if 'qc_flag' not in df_wave:
        df_wave['qc_flag'] = 'good'
    if 'qc_reasons' not in df_wave:
        df_wave['qc_reasons'] = ''
    reasons = [[c for c in str(r).split(';') if c] if isinstance(r, str) else [] for r in df_wave['qc_reasons']]
    dives = df_wave['dive'].astype(int).values
    swh = pd.to_numeric(df_wave['swh'], errors='coerce').values.astype(float)
    t = np.array([times.get(int(d), np.nan) for d in dives], dtype=float)
    ok = np.array([str(f) != 'bad' for f in df_wave['qc_flag']]) & np.isfinite(swh) & (swh > 0)

    # Hs jumps: neighbours among the spectra not flagged bad, with a time, in time order
    cand = np.where(ok & np.isfinite(t))[0]
    cand = cand[np.argsort(t[cand], kind='stable')]
    for i in range(n):
        if not (np.isfinite(swh[i]) and swh[i] > 0 and np.isfinite(t[i])):
            continue
        others = cand[cand != i]
        before = others[(t[others] <= t[i]) & (t[others] >= t[i] - WAVE_QC_HS_WINDOW_S)]
        after = others[(t[others] > t[i]) & (t[others] <= t[i] + WAVE_QC_HS_WINDOW_S)]
        neigh = np.concatenate([before[-WAVE_QC_HS_NEIGHBOURS:], after[:WAVE_QC_HS_NEIGHBOURS]])
        if len(neigh) < WAVE_QC_HS_MIN_NEIGHBOURS:
            continue
        ratio = swh[i] / np.median(swh[neigh])
        if not (1 / WAVE_QC_HS_RATIO <= ratio <= WAVE_QC_HS_RATIO):
            reasons[i].append('hs_jump')
        elif not (1 / WAVE_QC_HS_RATIO_MINOR <= ratio <= WAVE_QC_HS_RATIO_MINOR):
            reasons[i].append('hs_jump_minor')

    # The float's H/V ratio
    if df_wave_spectra is not None and len(df_wave_spectra) > 0:
        s = df_wave_spectra[['dive', 'freq', 'Szz', 'Sxx', 'Syy']].apply(pd.to_numeric, errors='coerce')
        s = s[(s['freq'] >= WAVE_QC_HV_BAND[0] - 1e-9) & (s['freq'] <= WAVE_QC_HV_BAND[1] + 1e-9)
              & s['dive'].isin(dives[ok])]
        if len(s) > 0:
            g = s.assign(h = s['Sxx'] + s['Syy']).groupby('dive')[['h', 'Szz']].sum(min_count=1)
            g = g[(g['Szz'] > 0) & np.isfinite(g['h'])]
            if len(g) > 0 and float(np.median(g['h'] / g['Szz'])) > WAVE_QC_HV_MAX:
                for r in reasons:
                    r.append('float_hv')

    # The flag is the worst of the dive's own (which includes a level set by hand, reason
    # 'manual') and the levels of the reasons
    dive_flags = [str(f) for f in df_wave['qc_flag']]
    reasons = [WaveQcSort(r) for r in reasons]
    df_wave['qc_reasons'] = [';'.join(r) for r in reasons]
    df_wave['qc_flag'] = [WaveQcWorst(f, WaveQcFlag([c for c in r if c != 'manual']))
                          for f, r in zip(dive_flags, reasons)]


# Wave parameters and spectra blanked when a spectrum is rejected (WaveQcReject)
WAVE_REJECT_PARAMS = ['mwd', 'period_peak', 'period_avg', 'period_zero', 'swh']
WAVE_REJECT_SPECTRA = ['Szz', 'Syy', 'Sxx', 'Cxy', 'Qzx', 'Qzy', 'a0', 'a1', 'a2', 'b1', 'b2',
                       'r1', 'r2', 'theta1', 'theta2']


def WaveQcReject(df_wave, df_wave_spectra):
    """Reject, in the aggregate tables, the spectra that WaveQcFloat flagged bad or probably bad
    (WAVE_QC_REJECT) but that the per-dive post-processing kept (finite swh): their wave
    parameters (WAVE_REJECT_PARAMS) and displacement spectra and directional coefficients
    (WAVE_REJECT_SPECTRA) become NaN, in place; qc_flag and qc_reasons are kept. The acceleration
    spectra (_g) are kept, as for the spectra the post-processing rejects. Returns the dives.

    It runs after all the checks, so the hs_jump neighbours are those of the post-processing
    results: rejecting a spectrum here does not change its neighbours' tests."""
    if df_wave is None or len(df_wave) < 1 or 'qc_flag' not in df_wave:
        return []
    swh = pd.to_numeric(df_wave['swh'], errors='coerce')
    rows = df_wave['qc_flag'].isin(WAVE_QC_REJECT) & swh.notna()
    dives = sorted(int(d) for d in df_wave.loc[rows, 'dive'])
    if not dives:
        return []
    for c in WAVE_REJECT_PARAMS:
        if c in df_wave:
            df_wave[c] = pd.to_numeric(df_wave[c], errors='coerce').astype(float)
            df_wave.loc[rows, c] = np.nan
    if df_wave_spectra is not None and len(df_wave_spectra) > 0:
        srows = df_wave_spectra['dive'].isin(dives)
        for c in WAVE_REJECT_SPECTRA:
            if c in df_wave_spectra:
                df_wave_spectra[c] = pd.to_numeric(df_wave_spectra[c], errors='coerce').astype(float)
                df_wave_spectra.loc[srows, c] = np.nan
    return dives

# The JSON file of an earlier startup session, <serial>_<dive>_<YYYYMMDD>T<HHMMSS>.json
# (xmtps-list2json.py JsonFileName)
STARTUP_SESSION_JSON = re.compile(r'/\d+_-\d+_\d{8}T\d{6}\.json$')

def FirstPositiveDiveEpoch(dives):
    """Return the earliest SBD message time of the dives numbered 0 or more, or None."""
    t = [ s.dt_epoch for d in dives if d.dive_num >= 0 for s in getattr(d, 'sbd', []) if s.dt_epoch > 0 ]
    return min(t) if t else None

def EarlierStartupVoltage(float_aggregate_data):
    """Return the BIT voltage of the latest earlier startup session (summary startup_sessions)
    that is not a reset in the field, received before the first positive dive's first message
    (the 'sbd' aggregate), with a voltage of 5-30 V; None if there is none."""
    sessions = float_aggregate_data.get('summary', {}).get('startup_sessions', [])
    t_dive = None
    df = float_aggregate_data.get('sbd')
    if isinstance(df, pd.DataFrame) and len(df):
        t = df[['dive', 'dt_epoch']].apply(pd.to_numeric, errors='coerce').dropna()
        t = t[(t['dive'] > 0) & (t['dt_epoch'] > 0)]
        t_dive = t['dt_epoch'].min() if len(t) else None
    v = None
    for s in sessions:
        if s.get('field_reset') or s.get('battery_start_v') is None:
            continue
        if t_dive is not None and s['dt_epoch'] > t_dive:
            continue
        if 5 < s['battery_start_v'] < 30:
            v = float(s['battery_start_v'])
    return v

def StartupFromSessions(float_data, summary):
    """Set the summary's startup SBD message and GPS fix from the latest earlier startup session
    that is not a reset in the field and came before the first dive numbered 0 or more: its latest
    message and its latest valid fix. Unchanged if there is none."""
    resets = set(s['session'] for s in summary.get('startup_sessions', []) if s['field_reset'])
    t_dive = FirstPositiveDiveEpoch(float_data.dives)
    best = None
    for d in getattr(float_data, 'startup_sessions', []):
        if (getattr(d, 'startup_session', '') or '') in resets:
            continue
        t = [ s for s in getattr(d, 'sbd', []) if s.dt_epoch > 0 ]
        if not t or (t_dive is not None and min(s.dt_epoch for s in t) > t_dive):
            continue
        last = max(t, key=lambda s: s.dt_epoch)
        if best is None or last.dt_epoch > best[0].dt_epoch:
            fixes = [ g for g in getattr(d, 'gps', []) if g.dt_epoch > 0 ]
            best = (last, max(fixes, key=lambda g: g.dt_epoch) if fixes else None)
    if best:
        summary['startup']['sbd'] = best[0]
        if best[1] is not None:
            summary['startup']['gps'] = best[1]

def EnergyEstimates(float_aggregate_data, float_id=None):
    """Return the float's estimated energy use per dive (the 'energy' aggregate), in J.

    The constants (ENERGY_*) were fitted to the SOLO-II energy plots, which this reproduces from
    the SOLO-II listing files; the ALAMO quantities used in their place are estimates too:
      pump_descent_j   the dive's first oil pump operation ('pump' energy, as in the pump plots)
      pump_ascent_j    the dive's other oil pump operations
                       (records with an unusable current, PumpCurrentInvalid, count as 0 in all
                       pump terms, as the pump plots leave them out)
      internal_res_j   battery internal resistance loss of the oil pump: sum (V0 - V) * I * t,
                       V0 = the dive's highest pump voltage (a lower bound of the no-load voltage)
      air_pump_j       surface.air_pump_current_a * surface.air_pump_runtime_s * V0
      ctd_profile_j    the CTD's energy per scan per raw profile sample (surface.prof_num_raw_samples,
                       else one per second of the ascent, 'cycle_timing' ascent_duration_s):
                       ENERGY_CTD_SBE_J_PER_SCAN (SBE 41CP) or ENERGY_CTD_RBR_J_PER_SAMPLE (RBR)
      ctd_drift_j      the CTD's energy per spot sample per drift sample ('drift' rows):
                       ENERGY_CTD_SBE_J_PER_SAMPLE or ENERGY_CTD_RBR_J_PER_SAMPLE
      ctd_surface_j    the same per surface time series sample ('surface' rows)
      iridium_j        ENERGY_IRIDIUM_W * the SBD sessions' durations: messages less than
                       ENERGY_IRIDIUM_SESSION_GAP_S apart form a session, lasting from the first
                       to the last message plus ENERGY_IRIDIUM_LAST_MSG_S
      gps_j            ENERGY_GPS_W * the sum of the dive's GPS times to fix (ttf_sec)
      wims_j           ENERGY_WIMS_W * ENERGY_WIMS_RUN_S per WIMS run (a 'wave' row with slen > 1);
                       0 for floats without WIMS
      maple_j          ENERGY_MAPLE_W * maple_s, maple_s the dive's ascent duration (ascent_s) for
                       a Micro-ALTO (serial in ENERGY_MAPLE_FLOATS, or a mission fwver whose
                       last byte is ENERGY_MAPLE_FW_PRODUCT); 0 for other floats
      self_discharge_j pack_rate_per_yr * pack_wh * 3600 * self_discharge_s / ENERGY_SECONDS_PER_YEAR;
                       the chemistry (pack_type) from the latest startup's 'engineering_data'
                       bit.battery_start_v (ENERGY_PACK_CHEMISTRY) unless the serial is in
                       ENERGY_PACK_OVERRIDES, pack_wh by float type and
                       chemistry (ENERGY_PACK_WH); self_discharge_s the battery age
                       (battery_age_s, from the earliest SBD message, or for a repacked float
                       the new pack's first startup, to the dive's last) gained
                       since the previous positive dive; for the first, only its own cycle
                       (cycle_timing total_duration_s, else the median gain)
      storage_j        the same for the first positive dive's battery age before its cycle (storage
                       and tests before deployment), storage_s, plus ENERGY_BLUETOOTH_W * storage_s
                       for a faulty board; in ENERGY_PIE_ONLY
      controller_j     (ENERGY_CONTROLLER_W, plus ENERGY_BLUETOOTH_W for a faulty board) *
                       self_discharge_s: the controller's quiescent drain over each dive's cycle.
                       bluetooth_fault is 1 when the float's earliest SBD message is before
                       ENERGY_BLUETOOTH_FIX_DATE, it was deployed (first positive dive) before
                       ENERGY_BLUETOOTH_FIXED_DEPLOYED, and it is not in ENERGY_BLUETOOTH_REFIT
                       (whose battery age counts from the refit date)
    The CTD is RBR when the mission ctdtype (else the BIT sensor type) says so, else SBE 41CP.
    total_j is the sum of the components. The inputs are kept as columns
    (ascent_s, profile_scans, drift_samples, surface_samples, iridium_s, gps_s, wims_s, maple_s,
    battery_age_s, self_discharge_s, storage_s, battery_start_v, pack_type, pack_wh, pack_rate_per_yr,
    bluetooth_fault). float_id (the serial) gives the float
    type; without it the float is taken as an ALAMO. Returns an empty
    DataFrame if the float has no dives.
    """

    def frame(key):
        df = float_aggregate_data.get(key)
        return df if isinstance(df, pd.DataFrame) and len(df) > 0 and 'dive' in df.columns else None

    # CTD type of the float: the latest mission configuration that gives it, else the BIT message
    ctdtype = ''
    df_mission = frame('mission')
    if df_mission is not None and 'ctdtype' in df_mission.columns:
        types = [t for t in df_mission.sort_values('dive')['ctdtype'] if isinstance(t, str) and t]
        ctdtype = types[-1] if types else ''
    df_eng = frame('engineering_data')
    if not ctdtype and df_eng is not None and 'bit.sensor_type_name' in df_eng.columns:
        types = [t for t in df_eng.sort_values('dive')['bit.sensor_type_name'] if isinstance(t, str) and t]
        ctdtype = types[-1] if types else ''
    if ctdtype.upper() == 'RBR':
        ctd_j_per_scan = ctd_j_per_sample = ENERGY_CTD_RBR_J_PER_SAMPLE
    else:
        ctd_j_per_scan, ctd_j_per_sample = ENERGY_CTD_SBE_J_PER_SCAN, ENERGY_CTD_SBE_J_PER_SAMPLE

    dives = set()
    for key in ('pump', 'sbd', 'gps', 'drift', 'surface', 'cycle_timing', 'engineering_data'):
        df = frame(key)
        if df is not None:
            dives |= set(pd.to_numeric(df['dive'], errors='coerce').dropna().astype(int))
    if not dives:
        return pd.DataFrame(columns=['dive', 'ctdtype'] + [c for c, _ in ENERGY_COMPONENTS] + ['total_j'])
    e = pd.DataFrame(index=pd.Index(sorted(dives), name='dive'))
    for col, _ in ENERGY_COMPONENTS:
        e[col] = 0.0

    # Oil pump, in listing order within each dive
    v0 = pd.Series(dtype=float)
    df = frame('pump')
    if df is not None:
        p = df[['dive', 'time', 'volt', 'curr', 'energy']].apply(pd.to_numeric, errors='coerce')
        p = p[p['dive'].notna()]
        p['dive'] = p['dive'].astype(int)
        p.loc[PumpCurrentInvalid(p['curr']), ['curr', 'energy']] = np.nan   # as the pump plots
        first = p.groupby('dive').cumcount() == 0
        e['pump_descent_j'] = p[first].groupby('dive')['energy'].sum(min_count=1).reindex(e.index).fillna(0)
        e['pump_ascent_j'] = p[~first].groupby('dive')['energy'].sum(min_count=1).reindex(e.index).fillna(0)
        v0 = p.groupby('dive')['volt'].max()
        loss = (p['dive'].map(v0) - p['volt']).clip(lower=0) * p['curr'] * p['time']
        e['internal_res_j'] = loss.groupby(p['dive']).sum(min_count=1).reindex(e.index).fillna(0)

    # Air pump and the profile's raw sample count, from the engineering data
    scans = pd.Series(np.nan, index=e.index)
    if df_eng is not None:
        g = df_eng[pd.to_numeric(df_eng['dive'], errors='coerce').notna()].copy()
        g['dive'] = pd.to_numeric(g['dive']).astype(int)
        g = g.groupby('dive').last()
        if 'surface.air_pump_current_a' in g.columns and 'surface.air_pump_runtime_s' in g.columns:
            air = (pd.to_numeric(g['surface.air_pump_current_a'], errors='coerce')
                   * pd.to_numeric(g['surface.air_pump_runtime_s'], errors='coerce') * v0.reindex(g.index))
            e['air_pump_j'] = air.reindex(e.index).fillna(0)
        if 'surface.prof_num_raw_samples' in g.columns:
            scans = pd.to_numeric(g['surface.prof_num_raw_samples'], errors='coerce').reindex(e.index)
            scans = scans.where(scans > 0)

    # CTD: profile scans (else one per second of ascent), drift and surface samples
    ascent_s = pd.Series(np.nan, index=e.index)
    df = frame('cycle_timing')
    if df is not None and 'ascent_duration_s' in df.columns:
        a = df[['dive', 'ascent_duration_s']].apply(pd.to_numeric, errors='coerce').dropna()
        ascent_s = a.groupby(a['dive'].astype(int))['ascent_duration_s'].last().reindex(e.index)
        ascent_s = ascent_s.where(ascent_s > 0)
    e['ascent_s'] = ascent_s
    e['profile_scans'] = scans.fillna(ascent_s).fillna(0)
    for key, col in (('drift', 'drift_samples'), ('surface', 'surface_samples')):
        df = frame(key)
        n = pd.to_numeric(df['dive'], errors='coerce').dropna().astype(int).value_counts() if df is not None else pd.Series(dtype=int)
        e[col] = n.reindex(e.index).fillna(0).astype(int)
    e['ctd_profile_j'] = ctd_j_per_scan * e['profile_scans']
    e['ctd_drift_j'] = ctd_j_per_sample * e['drift_samples']
    e['ctd_surface_j'] = ctd_j_per_sample * e['surface_samples']

    # Iridium: SBD sessions
    iridium_s = pd.Series(0.0, index=e.index)
    df = frame('sbd')
    if df is not None:
        s = df[['dive', 'dt_epoch']].apply(pd.to_numeric, errors='coerce').dropna()
        for dive, t in s.groupby(s['dive'].astype(int))['dt_epoch']:
            t = np.sort(t.values)
            breaks = np.where(np.diff(t) > ENERGY_IRIDIUM_SESSION_GAP_S)[0]
            starts = np.concatenate(([0], breaks + 1))
            ends = np.concatenate((breaks, [len(t) - 1]))
            if dive in iridium_s.index:
                iridium_s[dive] = float(sum(t[b] - t[a] + ENERGY_IRIDIUM_LAST_MSG_S for a, b in zip(starts, ends)))
    e['iridium_s'] = iridium_s
    e['iridium_j'] = ENERGY_IRIDIUM_W * iridium_s

    # GPS: time to fix
    gps_s = pd.Series(0.0, index=e.index)
    df = frame('gps')
    if df is not None and 'ttf_sec' in df.columns:
        f = df[['dive', 'ttf_sec']].apply(pd.to_numeric, errors='coerce').dropna()
        f = f[f['ttf_sec'] > 0]
        gps_s = f.groupby(f['dive'].astype(int))['ttf_sec'].sum().reindex(e.index).fillna(0)
    e['gps_s'] = gps_s
    e['gps_j'] = ENERGY_GPS_W * gps_s

    # WIMS: one run per dive with wave data
    wims_s = pd.Series(0.0, index=e.index)
    df = frame('wave')
    if df is not None:
        w = df[['dive']].apply(pd.to_numeric, errors='coerce')
        if 'slen' in df.columns:
            w = w[pd.to_numeric(df['slen'], errors='coerce') > 1]
        w = w.dropna()
        wims_s = (ENERGY_WIMS_RUN_S * w.groupby(w['dive'].astype(int)).size()).reindex(e.index).fillna(0)
    e['wims_s'] = wims_s
    e['wims_j'] = ENERGY_WIMS_W * wims_s

    # MAPLe microstructure system (Micro-ALTO): runs during each dive's ascent
    try:
        maple = int(float_id) in ENERGY_MAPLE_FLOATS
    except (TypeError, ValueError):
        maple = False
    dm = frame('mission')
    if not maple and dm is not None and 'fwver' in dm.columns:
        maple = dm['fwver'].dropna().astype(str).str.lower().str.endswith(ENERGY_MAPLE_FW_PRODUCT).any()
    e['maple_s'] = ascent_s.fillna(0.0) if maple else 0.0
    e['maple_j'] = ENERGY_MAPLE_W * e['maple_s']

    # Battery self-discharge, from the pack told by the voltage of the latest startup before the first
    # dive (startups in time order, by their first SBD message). A repacked float has
    # startups with the old pack's voltage before those with the new one: the new pack's first
    # startup is the earliest of the latest run of startups whose voltage tells the same chemistry.
    try:
        alto = int(float_id) >= ENERGY_ALTO_MIN_SERIAL
    except (TypeError, ValueError):
        alto = False
    try:
        override = ENERGY_PACK_OVERRIDES.get(int(float_id))
    except (TypeError, ValueError):
        override = None
    def chemistry(volt):
        if override:
            return override
        for name, min_v, _ in ENERGY_PACK_CHEMISTRY:
            if volt >= min_v:
                return name
        return ''
    start_v, pack_dive, age_from_first_msg = np.nan, None, False
    if df_eng is not None and 'bit.battery_start_v' in df_eng.columns:
        v = df_eng[['dive', 'bit.battery_start_v']].apply(pd.to_numeric, errors='coerce').dropna()
        v = v[(v['bit.battery_start_v'] > 5) & (v['bit.battery_start_v'] < 30)]
        # a reset in the field is not a startup of the pack: its voltage is of a used pack
        resets = [ r['dive'] for r in float_aggregate_data.get('summary', {}).get('field_resets', []) ]
        v = v[~v['dive'].isin(resets)]
        startups = v[v['dive'] < 0]
        v = startups if len(startups) else v
        if len(v):
            v = v.groupby(v['dive'].astype(int))['bit.battery_start_v'].last()
            # in time order: by each startup's first SBD message, else by dive number (startups are
            # numbered -1, -2, ... in the order they are received, so the most negative is the latest)
            order = pd.Series(-v.index.values.astype(float), index=v.index)
            df_s = frame('sbd')
            if df_s is not None:
                ts = df_s[['dive', 'dt_epoch']].apply(pd.to_numeric, errors='coerce').dropna()
                ts = ts[ts['dt_epoch'] > 0].groupby(ts['dive'].astype(int))['dt_epoch'].min()
                if v.index.isin(ts.index).all():
                    order = ts.reindex(v.index)
                    # only the startups before the first dive (a float can be started up again later);
                    # the earliest positive dive in time, since a reset in the field restarts the dive
                    # numbers and its startup then precedes dive 1 but not the dives before it
                    first = ts[ts.index > 0]
                    if len(first):
                        before = order <= first.min()
                        if before.any():
                            v, order = v[before], order[before]
                        else:
                            age_from_first_msg = True   # no startup before the first dive
            v = v[order.sort_values(kind='stable').index]
            latest = v.index[-1]
            start_v = float(v[latest])
            pack_dive = None if age_from_first_msg else latest
            if pack_dive is not None and (v.index < 0).all():
                for dive in v.index[::-1]:
                    if chemistry(v[dive]) != chemistry(start_v):
                        break
                    pack_dive = dive
    if not np.isfinite(start_v):
        # no startup voltage outside the resets in the field (only the latest session of each
        # startup dive number is among the dives): that of the latest earlier session that is
        # not a reset, before the first dive (StartupSessions); the battery age is unchanged
        sv = EarlierStartupVoltage(float_aggregate_data)
        if sv is not None:
            start_v = sv
    pack_type, pack_wh, pack_rate = '', np.nan, np.nan
    if np.isfinite(start_v) or override:
        # an override also applies when no startup voltage was received
        pack_type = override or chemistry(start_v)
        for name, _, rate in ENERGY_PACK_CHEMISTRY:
            if name == pack_type:
                pack_rate = rate
                pack_wh = ENERGY_PACK_WH[('alto' if alto else 'alamo', name)]
    # Battery age: time since the float's earliest received SBD message, at each dive's last message;
    # each dive with a positive number gets the age gained since the previous one (dive 1 since the
    # earliest message), so the dives add up to the whole time since the first message
    battery_age_s = pd.Series(np.nan, index=e.index)
    self_discharge_s = pd.Series(0.0, index=e.index)
    storage_s = pd.Series(0.0, index=e.index)
    bluetooth_fault = False
    df = frame('sbd')
    if df is not None:
        t = df[['dive', 'dt_epoch']].apply(pd.to_numeric, errors='coerce').dropna()
        t = t[t['dt_epoch'] > 0]
        if len(t):
            t0 = t['dt_epoch'].min()
            fix = pd.Timestamp(ENERGY_BLUETOOTH_FIX_DATE, tz='UTC').timestamp()
            bluetooth_fault = t0 < fix
            # floats deployed (first positive dive) from ENERGY_BLUETOOTH_FIXED_DEPLOYED on have the fixed board
            t_dep = t.loc[t['dive'] > 0, 'dt_epoch']
            if len(t_dep) and t_dep.min() >= pd.Timestamp(ENERGY_BLUETOOTH_FIXED_DEPLOYED, tz='UTC').timestamp():
                bluetooth_fault = False
            try:
                refit = ENERGY_BLUETOOTH_REFIT.get(int(float_id))
            except (TypeError, ValueError):
                refit = None
            if refit:
                after = t.loc[t['dt_epoch'] >= pd.Timestamp(refit, tz='UTC').timestamp(), 'dt_epoch']
                if len(after):
                    # new board and new batteries: the pack's age from the first message after the refit
                    t0 = max(t0, after.min())
                    bluetooth_fault = False
            if pack_dive is not None and pack_dive < 0:
                # a repacked float: from the new pack's first startup
                t_pack = t.loc[t['dive'].astype(int) == pack_dive, 'dt_epoch']
                if len(t_pack):
                    t0 = max(t0, t_pack.min()) if refit else t_pack.min()
            # the battery age at each dive from its first message: a float resends a lost packet of
            # an earlier dive at a later surfacing (11213, dives 40 and 43 resent at dive 48), so a
            # dive's last message can be days after it
            t_first = t.groupby(t['dive'].astype(int))['dt_epoch'].min()
            age = (t_first - t0).reindex(e.index)
            age = age.where(age >= 0)            # startups of a replaced pack
            battery_age_s = age
            # positive dives in time order (by their first message), not by number: a reset in the
            # field restarts the dive numbers
            a = age[age.index > 0].dropna()
            a = a.loc[t_first.reindex(a.index).sort_values(kind='stable').index].cummax()
            self_discharge_s = a.diff().fillna(a).clip(lower=0).reindex(e.index).fillna(0)
            # the first positive dive: its own cycle (cycle_timing total_duration_s, else the median
            # of the other dives' gains) is self-discharge, the time before it storage
            if len(a):
                d1 = a.index[0]
                cyc = np.nan
                ct = frame('cycle_timing')
                if ct is not None and 'total_duration_s' in ct.columns:
                    c = ct[['dive', 'total_duration_s']].apply(pd.to_numeric, errors='coerce').dropna()
                    c = c[(c['dive'] == d1) & (c['total_duration_s'] > 0)]
                    cyc = float(c['total_duration_s'].iloc[-1]) if len(c) else np.nan
                if not np.isfinite(cyc):
                    rest = self_discharge_s[self_discharge_s.index > d1]
                    cyc = float(rest[rest > 0].median()) if (rest > 0).any() else 0.0
                total = float(self_discharge_s[d1])
                storage_s[d1] = max(total - cyc, 0.0)
                self_discharge_s[d1] = total - storage_s[d1]
    e['battery_age_s'] = battery_age_s
    e['self_discharge_s'] = self_discharge_s
    e['storage_s'] = storage_s
    e['battery_start_v'] = start_v
    e['pack_type'] = pack_type
    e['pack_wh'] = pack_wh
    e['pack_rate_per_yr'] = pack_rate
    e['self_discharge_j'] = (pack_rate * pack_wh * 3600 * self_discharge_s
                             / ENERGY_SECONDS_PER_YEAR) if np.isfinite(pack_wh) else 0.0
    e['bluetooth_fault'] = int(bluetooth_fault)
    bt_w = ENERGY_BLUETOOTH_W if bluetooth_fault else 0.0
    # Storage: self-discharge, and a faulty board's Bluetooth drain, before the first dive's cycle
    e['storage_j'] = ((pack_rate * pack_wh * 3600 * storage_s
                       / ENERGY_SECONDS_PER_YEAR) if np.isfinite(pack_wh) else 0.0) + bt_w * storage_s
    # Controller quiescent drain over the same per-cycle time as self-discharge
    e['controller_j'] = (ENERGY_CONTROLLER_W + bt_w) * self_discharge_s

    e['total_j'] = e[[c for c, _ in ENERGY_COMPONENTS]].sum(axis=1)
    e.insert(0, 'ctdtype', ctdtype)
    e = e.reset_index()
    cols = [c for c, _ in ENERGY_COMPONENTS] + ['total_j']
    e[cols] = e[cols].round(1)
    return e

def GpsSurfacing(dive_num, idx):
    """Return the surfacing a GPS fix was taken at: the dive it ends, or None for no surfacing.

    A fix with idx 1 (start of dive N) is taken at the surfacing that ended dive N - 1; idx 0, 2
    and 3 (after the diagnostic dive, end of dive, after an abort) at the one that ended dive N.
    Built-in test fixes (idx 5) and fixes of negative (pre-deployment) dives get None.
    """
    if dive_num < 0:
        return None
    if idx == 1:
        return dive_num - 1
    if idx in (0, 2, 3):
        return dive_num
    return None

def ValidGps(df):
    """Return the rows of a 'gps' aggregate DataFrame whose fix is valid (column 'valid', which
    is False for the fixes RejectGpsSubmergedSpeed rejected); all rows if there is no such column."""
    if 'valid' not in df.columns:
        return df
    return df[df['valid'].astype(bool)]

def RejectGpsSubmergedSpeed(float_data, float_id):
    """Mark the GPS fixes that imply a submerged speed over GPS_MAX_SUBMERGED_SPEED_MPS invalid.

    Groups the valid fixes of the deployed dives by surfacing (GpsSurfacing) and, for each fix,
    takes the apparent speed to the previous and to the next surfacing that has fixes: the
    distance to the median position of that surfacing's fixes over the time to its nearest fix,
    so across one dive. A fix is a candidate when every one of those speeds (one at the first and
    last surfacing) is over the limit. The candidate over the limit on the most sides, then with
    the largest smaller speed, is rejected (its qc_reject set, so Position.is_valid is False),
    and the speeds are computed again without it, until no candidate is left. A bad fix in
    surfacing k so drags only its own speeds over the limit, not those of the fixes around it.

    The rejected fixes stay in the 'gps' aggregate (<id>_gps.json) with valid False and qc_reject
    'submerged_speed'. Returns a DataFrame of them (dive, dt_epoch, dt_str, lat, lon, cep_km, idx,
    speed_prev_mps, speed_next_mps), empty if none; each is also logged.
    """
    fixes = []
    for dive in float_data.dives:
        for g in getattr(dive, 'gps', None) or []:
            s = GpsSurfacing(dive.dive_num, g.idx)
            if s is not None and g.is_valid():
                fixes.append((s, dive.dive_num, g))
    rows = []
    while len(fixes) > 2:
        surf = {}
        for s, _, g in fixes:
            surf.setdefault(s, []).append(g)
        keys = sorted(surf)
        ref = { s: (float(np.median([ g.lat for g in surf[s] ])),
                    float(np.median([ g.lon for g in surf[s] ])),
                    min(g.dt_epoch for g in surf[s]), max(g.dt_epoch for g in surf[s])) for s in keys }
        pos = { s: i for i, s in enumerate(keys) }
        best = None
        for s, dive_num, g in fixes:
            v = [np.nan, np.nan]     # speed from the previous surfacing, to the next one
            for k, j in enumerate((pos[s] - 1, pos[s] + 1)):
                if j < 0 or j >= len(keys):
                    continue
                lat, lon, t0, t1 = ref[keys[j]]
                dt = (g.dt_epoch - t1) if k == 0 else (t0 - g.dt_epoch)
                if dt > 0:
                    v[k] = Geodesic.WGS84.Inverse(g.lat, g.lon, lat, lon)['s12'] / dt
            vv = [ x for x in v if np.isfinite(x) ]
            if len(vv) < 1 or min(vv) <= GPS_MAX_SUBMERGED_SPEED_MPS:
                continue
            key = (len(vv), min(vv))
            if best is None or key > best[0]:
                best = (key, dive_num, g, v)
        if best is None:
            break
        _, dive_num, g, v = best
        g.qc_reject = 'submerged_speed'
        fixes = [ f for f in fixes if f[2] is not g ]
        rows.append(dict(dive = dive_num, dt_epoch = g.dt_epoch, dt_str = g.dt_str, lat = g.lat, lon = g.lon,
                         cep_km = g.cep_km, idx = g.idx,
                         speed_prev_mps = round(v[0], 3), speed_next_mps = round(v[1], 3)))
        logger.info('Float {}: GPS fix of dive {} at {} ({:.5f}, {:.5f}) rejected, submerged speed {:.2f} / {:.2f} m/s'.format(
            float_id, dive_num, g.dt_str, g.lat, g.lon, v[0], v[1]))
    return pd.DataFrame(rows, columns = [ 'dive', 'dt_epoch', 'dt_str', 'lat', 'lon', 'cep_km', 'idx',
                                          'speed_prev_mps', 'speed_next_mps' ])

def AggregateDiveData():
    """Aggregate the dives of each float in float_map into float_aggregate_map.

    For each float, concatenates the per-dive data into pandas DataFrames, one per key: 'ascent',
    'descent', 'drift', 'profile', 'pump', 'surface', 'gps', 'sbd', 'sbd_type' (the SBT lines;
    empty for dives listed before build 3352), 'sbd_session' (the empty Iridium uploads and failed
    transfers, SBE and SBF lines, with kind 'empty' or 'failed'), 'engineering', and 'wave' and
    'wave_spectra' (both removed when either is empty), and 'microstructure' and
    'microstructure_bands' (MAPLe spectra records and bands of micro-ALTO floats; only when some
    dive has them). 'mission', 'engineering_data' (all
    engineering values, one row per dive, columns no dive reports dropped) and
    'engineering_errors' are added only when some dive JSON has those fields. It then derives
    'profile_position' (the dive's first GPS fix with idx 0 or 2, else the next dive's fix with
    idx 1, else the surface start time without a position), 'iridium_position' (composite
    positions of the SBD messages within a CPOS_SPAN_SECONDS window, also used for profiles
    without a GPS fix when their CEP is at most CPOS_MAX_CEP_KM), 'displacement_submerged',
    'displacement_surface', 'cycle_timing', 'energy' (EnergyEstimates), and the 'summary' dict (startup, deployment and
    latest GPS fix and SBD message, firmware version, CTD type, age, latest cycle, duration,
    depth, ...). 'id' holds the float's id object.

    A failure for one dive or data type is logged and skipped, and a failure for one float leaves
    it out of float_aggregate_map; with --halt-on-error (-H) either raises instead. Any exception
    that escapes is re-raised as 'Failed to aggregate dive data.'
    """
    
    global float_map
    global float_aggregate_map
    
    try:
        
        # Iterate over floats:
        
        for float_id in float_map.keys():
            
            logger.info('Aggregating data for float {:04d}...'.format(float_id))
            
            try:

                float_data = float_map[float_id]

                # Reject GPS fixes with an impossible submerged speed, before any fix is used
                try:
                    RejectGpsSubmergedSpeed(float_data, float_id)
                except Exception as exc:
                    errstr = 'Failed to check GPS submerged speeds for float {}'.format(float_id)
                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))

                float_aggregate_data = {
                    'id':       float_data.id,
                    'ascent':   
                        pd.DataFrame(columns = [ 'dive', 
                                                 'pres', 
                                                 'dt_epoch', 
                                                 'dt_ref_delta_sec', 
                                                 'dt_str', 
                                                 'phase_code', 
                                                 'rate',
                                                 ]) ,
                    'descent':  
                        pd.DataFrame(columns = [ 'dive', 
                                                 'pres', 
                                                 'dt_epoch', 
                                                 'dt_ref_delta_sec', 
                                                 'dt_str', 
                                                 'phase_code', 
                                                 'rate',
                                                 ]) ,
                    'drift':    
                        pd.DataFrame(columns = [ 'dive', 
                                                 'pres', 
                                                 'temp', 
                                                 'saln', 
                                                 'dens', 
                                                 'sigma0',
                                                 'dt_epoch', 
                                                 'dt_ref_delta_sec', 
                                                 'dt_str',                                                 
                                                 ]),
                    'engineering': 
                        pd.DataFrame(columns = [ 'dive', 
                                                 'ascent_dt_epoch', 
                                                 'ascent_dt_str', 
                                                 'ascent_vac0', 
                                                 'ascent_vac1' 
                                                 'descent_dt_epoch', 
                                                 'descent_dt_str', 
                                                 'descent_vac0', 
                                                 'descent_vac1' 
                                                 'drift_dt_epoch', 
                                                 'drift_dt_str', 
                                                 'drift_vac0', 
                                                 'drift_vac1' 
                                                 'surface_dt_epoch', 
                                                 'surface_dt_str', 
                                                 'surface_vac0', 
                                                 'surface_vac1',
                                                 ]),
                    'gps':      
                        pd.DataFrame(columns = [ 'dive', 
                                                 'dt_epoch', 
                                                 'dt_str', 
                                                 'lat', 
                                                 'lon', 
                                                 'cep_km', 
                                                 'idx', 
                                                 'ttf_sec', 
                                                 'nsat', 
                                                 'snr_min', 
                                                 'snr_avg', 
                                                 'snr_max', 
                                                 'hdop',
                                                 'valid',
                                                 'qc_reject',  ]) ,
                    'iridium_position': 
                        pd.DataFrame(columns = [ 'dive', 
                                                 'dt_epoch', 
                                                 'dt_str', 
                                                 'dt_min_epoch', 
                                                 'dt_min_str', 
                                                 'dt_max_epoch', 
                                                 'dt_max_str', 
                                                 'lat', 
                                                 'lon', 
                                                 'cep_km', 
                                                 'num_pos', ]) ,                   
                    'profile':  
                        pd.DataFrame(columns = [ 'dive', 'pres', 'temp', 'tcnd', 'saln', 'saln_corr', 'dens', 'sigma0', ]),
                    'profile_position': 
                        pd.DataFrame(columns = [ 'dive', 'dt_epoch', 'dt_str', 'lat', 'lon', 'cep_km', 'src' ]),
                    'pump':      
                        pd.DataFrame(columns = [ 'dive', 
                                                 'pres', 
                                                 'time', 
                                                 'volt', 
                                                 'curr', 
                                                 'vac', 
                                                 'power',
                                                 'energy',
                                                 ]) ,
                    'sbd':      
                        pd.DataFrame(columns = [ 'dive', 
                                                 'dt_epoch', 
                                                 'dt_str', 
                                                 'lat', 
                                                 'lon', 
                                                 'cep_km', 
                                                 'size_b',
                                                 'momsn',
                                                 'mtmsn',
                                                 'pid',
                                                 ]) ,
                    'sbd_session':
                        pd.DataFrame(columns = [ 'dive',
                                                 'dt_epoch',
                                                 'dt_str',
                                                 'lat',
                                                 'lon',
                                                 'cep_km',
                                                 'momsn',
                                                 'mtmsn',
                                                 'status',
                                                 'status_text',
                                                 'kind',
                                                 ]) ,
                    'sbd_type':
                        pd.DataFrame(columns = [ 'dive',
                                                 'ids',
                                                 'name',
                                                 'nblob',
                                                 'size_b',
                                                 'nvalues',
                                                 'raw_b',
                                                 ]) ,
                    'surface':
                        pd.DataFrame(columns = [ 'dive', 
                                                 'dt_epoch', 
                                                 'dt_str', 
                                                 'pres',
                                                 'temp',
                                                 'pres_corr',
                                                 ]),
                    'wave':      
                        pd.DataFrame(columns = [ 'dive', 
                                                 'mwd',
                                                 'declination',
                                                 'direction_ref',
                                                 'period_peak', 
                                                 'period_avg',
                                                 'period_zero',
                                                 'swh',                                                  
                                                 ]),
                    'wave_spectra':      
                        pd.DataFrame(columns = [ 'dive', 
                                                 'freq', 
                                                 'Szz_g', 
                                                 'Syy_g', 
                                                 'Sxx_g', 
                                                 'Cxy_g', 
                                                 'Qzx_g',
                                                 'Qzy_g', 
                                                 'Szz', 
                                                 'Syy', 
                                                 'Sxx', 
                                                 'Cxy', 
                                                 'Qzx',
                                                 'Qzy', 
                                                 'a0',
                                                 'a1',
                                                 'a2',
                                                 'b1',
                                                 'b2',
                                                 'r1',
                                                 'r2',
                                                 'theta1',
                                                 'theta2',
                                                 ]),
                    'cycle_timing':
                        pd.DataFrame(columns = [ 'dive', 
                                                 'ascent_dt_epoch', 
                                                 'ascent_dt_str', 
                                                 'ascent_duration_s',
                                                 'descent_dt_epoch', 
                                                 'descent_dt_str', 
                                                 'descent_duration_s',
                                                 'drift_dt_epoch', 
                                                 'drift_dt_str',
                                                 'drift_duration_s',
                                                 'surface_dt_epoch', 
                                                 'surface_dt_str',
                                                 'surface_duration_s',
                                                 'total_duration_s',
                                                 ]),                    
                    'displacement_submerged':      
                        pd.DataFrame(columns = [ 'dive', 
                                                 'azi', 
                                                 'dist_m', 
                                                 'duration_s',
                                                 'speed_mps', 
                                                 'pos1_dt_epoch',
                                                 'pos1_dt_str',
                                                 'pos1_lat',
                                                 'pos1_lon',
                                                 'pos2_dt_epoch',
                                                 'pos2_dt_str',
                                                 'pos2_lat',
                                                 'pos2_lon',
                                                 ]) ,
                    'displacement_surface':      
                        pd.DataFrame(columns = [ 'dive', 
                                                 'azi', 
                                                 'dist_m', 
                                                 'duration_s',
                                                 'speed_mps', 
                                                 'pos1_dt_epoch',
                                                 'pos1_dt_str',
                                                 'pos1_lat',
                                                 'pos1_lon',
                                                 'pos2_dt_epoch',
                                                 'pos2_dt_str',
                                                 'pos2_lat',
                                                 'pos2_lon',
                                                 ]) ,
                    'figures': None,
                    'summary' : { 
                        'json_vers': JSON_VERSION,
                        'id': float_data.id,
                        'age': -999,
                        'fwver': '',
                        'ctdtype': '',
                        'profdepthsum': 0, 
                        # True once end-of-dive data (profile, rise or surface data) of a dive 0 or
                        # later has arrived; the summary page lists only such floats
                        'end_of_dive': False,
                        'max_dive_pres': -999.0,   # dBar; set after all dives are read
                        'type': 'ALTO' if float_data.id.whoi > 10000 else 'ALAMO',
                        'startup':  { 
                            'gps': Gps(), 
                            'sbd': Sbd(),
                            },
                        'deployment': {
                            'gps': Gps(),
                            'sbd': Sbd(),
                            },       
                        'latest': {
                            'gps': Gps(),
                            'sbd': Sbd(),
                            'cycle': -999,
                            'duration': -999,
                            'nsbd': -999,
                            'depth': -999,
                            },                            
                        },
                        
                        
                }
                
                dives = sorted([dive_data.dive_num for dive_data in float_data.dives])

                # Launch time from the metadata, and the startup dives of resets in the field,
                # which are not the float's startup (summary slots, energy, maps)
                launch_epoch, launch_status = launch_times.get(float_id, (None, ''))
                field_resets = FieldResetDives(float_data.dives, launch_epoch)
                deploy_min_epoch = launch_epoch - DEPLOYMENT_BEFORE_LAUNCH_S if launch_epoch is not None else -1
                float_aggregate_data['summary']['launch'] = dict(
                    dt_epoch = launch_epoch if launch_epoch is not None else -1,
                    dt_str = DateTime().dt_from_epoch(launch_epoch).dt_str if launch_epoch is not None else '',
                    status = launch_status,
                    )
                float_aggregate_data['summary']['field_resets'] = [
                    dict(dive = int(n), dt_epoch = int(t), dt_str = DateTime().dt_from_epoch(t).dt_str)
                    for n, t in sorted(field_resets.items(), key=lambda x: x[1]) ]
                # Earlier sessions of the startup dive numbers (dated listings): their time, BIT
                # voltage and whether each is a reset in the field; used only when the latest
                # sessions leave no startup (summary startup) or no startup voltage (energy)
                float_aggregate_data['summary']['startup_sessions'] = StartupSessions(
                    getattr(float_data, 'startup_sessions', []), float_data.dives, launch_epoch)
                if field_resets:
                    logger.info('Float {}: startup dive(s) {} are resets in the field (after launch {})'.format(
                        float_id, ', '.join(str(n) for n in sorted(field_resets, reverse=True)),
                        float_aggregate_data['summary']['launch']['dt_str']))

                # Aggregate ascent data
                
                logger.debug('Aggregating ascent data for float {:04d}...'.format(float_id))
                for dive_data in float_data.dives:
                    
                    dive_num = dive_data.dive_num
                    
                    try: 
                        
                        if(dive_num < 0):
                            continue
                        
                        logger.debug('Aggregating ascent data for float {:04d}, dive {:d}...'.format(float_id, dive_num))
                        
                        ascent_data = dive_data.ascent
                        df_profile = pd.DataFrame(
                            {
                                'dive':             np.array([dive_data.dive_num] * ascent_data.n, dtype='int'),
                                'pres':             np.array(FitLength(ascent_data.pres, ascent_data.n), dtype='float'),
                                'dt_epoch':         np.array(FitLength(ascent_data.dt_epoch, ascent_data.n), dtype='float'),
                                'dt_ref_delta_sec': np.array(FitLength(ascent_data.dt_ref_delta_sec, ascent_data.n), dtype='float'),
                                'dt_str':           np.array(FitLength(ascent_data.dt_str, ascent_data.n, ''), dtype='str'),
                                'phase_code':       np.array(FitLength(ascent_data.phase_code, ascent_data.n, -1), dtype='int'),
                                'rate':             np.array(FitLength(ascent_data.rate, ascent_data.n), dtype='float')*100,
                            }
                        )
                        float_aggregate_data['ascent'] = AppendRows(float_aggregate_data['ascent'], df_profile)
                        if ascent_data.n > 0:
                            float_aggregate_data['summary']['end_of_dive'] = True
                        
                        # Append NaNs to separate dives
                        
                        df_profile = pd.DataFrame(
                            {
                                'dive':             np.array([dive_data.dive_num], dtype='int'),
                                'pres':             np.array([np.nan], dtype='float'),
                                'dt_epoch':         np.array([np.nan], dtype='float'),
                                'dt_ref_delta_sec': np.array([np.nan], dtype='float'),
                                'dt_str':           np.array([np.nan], dtype='str'),
                                'phase_code':       np.array([-1], dtype='int'),
                                'rate':             np.array([np.nan], dtype='float'),
                            }
                        )
                        float_aggregate_data['ascent'] = AppendRows(float_aggregate_data['ascent'], df_profile)
                        
                        # Get Summary data
                        
                        if not np.isnan(ascent_data.pres).all():
                        
                            
                        
                            if dive_num == dives[-1] and len(ascent_data.pres) > 1:
                                float_aggregate_data['summary']['latest']['depth'] = np.nanmax([np.nanmax(ascent_data.pres), float_aggregate_data['summary']['latest']['depth']])
                  
                    except Exception as exc:
                        
                        errstr = 'Failed to aggregate ascent data for float {}, dive {}'.format(float_id, dive_num)
                        
                        if hasattr(args, 'halt') and args.halt:
                            raise Exception(errstr)
                        logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                            
                # Aggregate descent data
                    
                logger.debug('Aggregating descent data for float {:04d}...'.format(float_id))
                for dive_data in float_data.dives: 
                    
                    dive_num = dive_data.dive_num
                    
                    try: 
                    
                        if(dive_num < 0):
                            continue
                        
                        logger.debug('Aggregating descent data for float {:04d}, dive {:d}...'.format(float_id, dive_num))
                        
                        descent_data = dive_data.descent
                        df_profile = pd.DataFrame(
                            {
                                'dive':             np.array([dive_data.dive_num] * descent_data.n, dtype='int'),
                                'pres':             np.array(FitLength(descent_data.pres, descent_data.n), dtype='float'),
                                'dt_epoch':         np.array(FitLength(descent_data.dt_epoch, descent_data.n), dtype='float'),
                                'dt_ref_delta_sec': np.array(FitLength(descent_data.dt_ref_delta_sec, descent_data.n), dtype='float'),
                                'dt_str':           np.array(FitLength(descent_data.dt_str, descent_data.n, ''), dtype='str'),
                                'phase_code':       np.array(FitLength(descent_data.phase_code, descent_data.n, -1), dtype='int'),
                                'rate':             np.array(FitLength(descent_data.rate, descent_data.n), dtype='float')*100,
                            }
                        )
                        float_aggregate_data['descent'] = AppendRows(float_aggregate_data['descent'], df_profile)
    
                        # Append NaNs to separate dives
    
                        df_profile = pd.DataFrame(
                            {
                                'dive':             np.array([dive_data.dive_num], dtype='int'),
                                'pres':             np.array([np.nan], dtype='float'),
                                'dt_epoch':         np.array([np.nan], dtype='float'),
                                'dt_ref_delta_sec': np.array([np.nan], dtype='float'),
                                'dt_str':           np.array([np.nan], dtype='str'),
                                'phase_code':       np.array([-1], dtype='int'),
                                'rate':             np.array([np.nan], dtype='float'),
                            }
                        )
                        float_aggregate_data['descent'] = AppendRows(float_aggregate_data['descent'], df_profile)
                        
                        # Get Summary data
                        
                        if not np.isnan(descent_data.pres).all():
                            if dive_num == dives[-1] and len(descent_data.pres) > 1:
                                float_aggregate_data['summary']['latest']['depth'] = np.nanmax([np.nanmax(descent_data.pres), float_aggregate_data['summary']['latest']['depth']])
                        
                    except Exception as exc:
                        
                        errstr = 'Failed to aggregate descent data for float {}, dive {}'.format(float_id, dive_num)
                        
                        if hasattr(args, 'halt') and args.halt:
                            raise Exception(errstr)
                        logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
    
                # Aggregate drift data
                
                logger.debug('Aggregating drift data for float {:04d}...'.format(float_id))
                for dive_data in float_data.dives: 
                    
                    dive_num = dive_data.dive_num
                    
                    try: 
                    
                        if(dive_num < 0):
                            continue
                        
                        logger.debug('Aggregating drift data for float {:04d}, dive {:d}...'.format(float_id, dive_num))
                        
                        drift_data = dive_data.drift
                        if(drift_data.n < 3):
                            continue
                        df_drift = pd.DataFrame(
                            {
                                'dive':     np.array([dive_data.dive_num] * drift_data.n, dtype='int'),
                                'pres':     np.array(drift_data.pres, dtype='float'),
                                'temp':     np.array(drift_data.temp, dtype='float'),
                                'saln':     np.array(drift_data.saln, dtype='float'),
                                'dens':     np.array(drift_data.dens, dtype='float'),
                                'sigma0':   np.array(drift_data.sigma0, dtype='float'),
                                'dt_epoch': np.array(drift_data.dt_epoch, dtype='float'),
                                'dt_ref_delta_sec': np.array(drift_data.dt_ref_delta_sec, dtype='float'),
                                'dt_str':   np.array(drift_data.dt_str, dtype='str'),
                            }
                        )
                        float_aggregate_data['drift'] = AppendRows(float_aggregate_data['drift'], df_drift)    
                    
                        df_drift = pd.DataFrame(
                            {
                                'dive':     np.array([dive_data.dive_num], dtype='int'),
                                'pres':     np.array(np.nan, dtype='float'),
                                'temp':     np.array(np.nan, dtype='float'),
                                'saln':     np.array(np.nan, dtype='float'),
                                'dens':     np.array(np.nan, dtype='float'),
                                'sigma0':   np.array(np.nan, dtype='float'),
                                'dt_epoch': np.array(np.nan, dtype='float'),
                                'dt_ref_delta_sec': np.array(np.nan, dtype='float'),
                                'dt_str':   np.array(np.nan, dtype='str'),
                            }
                        )
                        float_aggregate_data['drift'] = AppendRows(float_aggregate_data['drift'], df_drift)    

                        
                        # Get Summary data
                        
                        if not np.isnan(drift_data.pres).all():
                            if dive_num == dives[-1] and len(drift_data.pres) > 1:
                                float_aggregate_data['summary']['latest']['depth'] = np.nanmax([np.nanmax(drift_data.pres), float_aggregate_data['summary']['latest']['depth']])
                            
                    except Exception as exc:
                        
                        errstr = 'Failed to aggregate drift data for float {}, dive {}'.format(float_id, dive_num)
                        
                        if hasattr(args, 'halt') and args.halt:
                            raise Exception(errstr)
                        logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                
                # Aggregate engineering data
                
                logger.debug('Aggregating engineering data for float {:04d}...'.format(float_id))
                try: 
                    
                    df_eng = pd.DataFrame({
                        'dive': np.array([x.dive_num for x in float_data.dives], dtype='int'),
                        'ascent_dt_epoch': np.array([x.engineering.ascent.dt_start.dt_epoch for x in float_data.dives], dtype='int'),
                        'ascent_dt_str': np.array([x.engineering.ascent.dt_start.dt_str for x in float_data.dives], dtype='str'),
                        'ascent_vac0': np.array([x.engineering.ascent.vac0 for x in float_data.dives], dtype='float'),
                        'ascent_vac1': np.array([x.engineering.ascent.vac1 for x in float_data.dives], dtype='float'),
                        'descent_dt_epoch': np.array([x.engineering.descent.dt_start.dt_epoch for x in float_data.dives], dtype='int'),
                        'descent_dt_str': np.array([x.engineering.descent.dt_start.dt_str for x in float_data.dives], dtype='str'),
                        'descent_vac0': np.array([x.engineering.descent.vac0 for x in float_data.dives], dtype='float'),
                        'descent_vac1': np.array([x.engineering.descent.vac1 for x in float_data.dives], dtype='float'),
                        'drift_dt_epoch': np.array([x.engineering.drift.dt_start.dt_epoch for x in float_data.dives], dtype='int'),
                        'drift_dt_str': np.array([x.engineering.drift.dt_start.dt_str for x in float_data.dives], dtype='str'),
                        'drift_vac0': np.array([x.engineering.drift.vac0 for x in float_data.dives], dtype='float'),
                        'drift_vac1': np.array([x.engineering.drift.vac1 for x in float_data.dives], dtype='float'),
                        'surface_dt_epoch': np.array([x.engineering.surface.dt_start.dt_epoch for x in float_data.dives], dtype='int'),
                        'surface_dt_str': np.array([x.engineering.surface.dt_start.dt_str for x in float_data.dives], dtype='str'),
                        'surface_vac0': np.array([x.engineering.surface.vac0 for x in float_data.dives], dtype='float'),
                        'surface_vac1': np.array([x.engineering.surface.vac1 for x in float_data.dives], dtype='float'),
                        })
                    
                    float_aggregate_data['engineering'] = df_eng

                except Exception as exc:
                    errstr = 'Failed to aggregate engineering data for float {}, dive {}'.format(float_id, dive_num)

                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))

                # Aggregate mission parameters and all engineering values (one row per dive), and
                # the engineering error codes. Dive JSON written before these fields existed has
                # none, so those dives are left out.

                logger.debug('Aggregating mission and engineering values for float {:04d}...'.format(float_id))
                try:

                    rows_mission, rows_eng, rows_err = [], [], []

                    for dive in float_data.dives:

                        mission = getattr(dive, 'mission', None)
                        if mission is not None and (mission.fwver or mission.parameters):
                            row = { 'dive': dive.dive_num, 'fwver': mission.fwver,
                                    'cfgver': getattr(mission, 'cfgver', ''), 'ctdtype': mission.ctdtype }
                            row.update(mission.parameters)
                            rows_mission.append(row)

                        row = { 'dive': dive.dive_num }
                        for section in ('descent', 'drift', 'ascent', 'surface', 'ice', 'bit'):
                            obj = getattr(dive.engineering, section, None)
                            if obj is None:
                                continue
                            for attr, value in vars(obj).items():
                                if isinstance(value, DateTime):
                                    value = value.dt_str
                                row[section + '.' + attr] = value
                        for section, cols in getattr(dive.engineering, 'extra', {}).items():
                            for col, value in cols.items():
                                row[section + '.' + col] = value
                        rows_eng.append(row)

                        for error in getattr(dive.engineering, 'errors', []):
                            rows_err.append(dict({ 'dive': dive.dive_num }, **error))

                    if rows_mission:
                        float_aggregate_data['mission'] = pd.DataFrame(rows_mission)
                    if rows_eng:
                        # Drop columns that no dive of this float reports (NaN, '' or unset times).
                        df = pd.DataFrame(rows_eng).replace('', np.nan)
                        float_aggregate_data['engineering_data'] = df.dropna(axis = 1, how = 'all')
                    if rows_err:
                        float_aggregate_data['engineering_errors'] = pd.DataFrame(rows_err)

                except Exception as exc:
                    errstr = 'Failed to aggregate mission and engineering values for float {}'.format(float_id)

                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))

                # Aggregate gps data:


                logger.debug('Aggregating GPS data for float {:04d}...'.format(float_id))
                for dive_data in float_data.dives: 
                    
                    dive_num = dive_data.dive_num
                    
                    try: 
                    
                        logger.debug('Aggregating GPS data for float {:04d}, dive {:d}...'.format(float_id, dive_num))
                        
                        gps_data = dive_data.gps
                        for gps_fix in gps_data:
                            
                            # Ignore invalid GPS fixes, except those rejected for their submerged
                            # speed (RejectGpsSubmergedSpeed), which are kept with valid False

                            qc_reject = getattr(gps_fix, 'qc_reject', '')
                            if qc_reject:
                                gps_fix.qc_reject = ''
                                ok = gps_fix.is_valid()
                                gps_fix.qc_reject = qc_reject
                                if not ok:
                                    continue
                            elif not gps_fix.is_valid():
                                continue
                            
                            # Generate dataframe entry
                        
                            df_gps = pd.DataFrame(
                                {
                                    'dive':     np.array([dive_data.dive_num], dtype='int'),
                                    'dt_epoch': np.array([gps_fix.dt_epoch], dtype='int'),
                                    'dt_str':   np.array([gps_fix.dt_str], dtype='str'),
                                    'lat':      np.array([gps_fix.lat], dtype='float'),
                                    'lon':      np.array([gps_fix.lon], dtype='float'),
                                    'cep_km':   np.array([gps_fix.cep_km], dtype='float'),
                                    'idx':      np.array([gps_fix.idx], dtype='int'),
                                    'ttf_sec':  np.array([gps_fix.ttf_sec], dtype='int'),
                                    'nsat':     np.array([gps_fix.nsat], dtype='int'),
                                    'snr_min':  np.array([gps_fix.snr_min], dtype='int'),
                                    'snr_avg':  np.array([gps_fix.snr_avg], dtype='int'),
                                    'snr_max':  np.array([gps_fix.snr_max], dtype='int'),
                                    'hdop':     np.array([gps_fix.hdop], dtype='float'),
                                    'valid':    np.array([not qc_reject], dtype='bool'),
                                    'qc_reject': np.array([qc_reject], dtype='str'),
                                }
                            )
                            float_aggregate_data['gps'] = AppendRows(float_aggregate_data['gps'], df_gps)
                            if qc_reject:
                                continue        # not a summary fix
                            
                            
                            # TODO Get summary data
                            
                            
                        
                            # Get startup GPS fix (not of a reset in the field)
                            if dive_num < 0 and dive_num not in field_resets and gps_fix.dt_epoch > float_aggregate_data['summary']['startup']['gps'].dt_epoch:
                                float_aggregate_data['summary']['startup']['gps'] = gps_fix

                            # Get deployment GPS fix (not before the metadata launch time)
                            if dive_num >= 0 and gps_fix.dt_epoch > float_aggregate_data['summary']['startup']['gps'].dt_epoch and gps_fix.dt_epoch >= deploy_min_epoch and (gps_fix.dt_epoch < float_aggregate_data['summary']['deployment']['gps'].dt_epoch or float_aggregate_data['summary']['deployment']['gps'].dt_epoch == -1):
                                float_aggregate_data['summary']['deployment']['gps'] = gps_fix
                                
                            # Get latest GPS fix
                            if dive_num >= 0 and gps_fix.dt_epoch > float_aggregate_data['summary']['latest']['gps'].dt_epoch:
                                float_aggregate_data['summary']['latest']['gps'] = gps_fix
                    except Exception as exc:
                        
                        errstr = 'Failed to aggregate gps data for float {}, dive {}'.format(float_id, dive_num)
                        
                        if hasattr(args, 'halt') and args.halt:
                            raise Exception(errstr)
                        logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                
                float_aggregate_data['gps'] = float_aggregate_data['gps'].sort_values('dt_epoch', ignore_index=True)
                
                # Aggregate Mission Parameters:
                
                logger.debug('Aggregating mission parameters for float {:04d}...'.format(float_id))
                for dive_data in float_data.dives: 
                    
                    # dive_num = dive_data.dive_num
                    
                    # Get Summary data:
                    
                    if len(dive_data.mission.fwver):
                        float_aggregate_data['summary']['fwver'] = dive_data.mission.fwver
                        
                    if len(dive_data.mission.ctdtype):
                        float_aggregate_data['summary']['ctdtype'] = dive_data.mission.ctdtype
                
                
                # Aggregate profile data:
                
                logger.debug('Aggregating profile data for float {:04d}...'.format(float_id))
                for dive_data in float_data.dives: 
                    
                    dive_num = dive_data.dive_num
                    
                    try: 
                    
                        if(dive_num < 0):
                            continue
                        
                        logger.debug('Aggregating profile data for float {:04d}, dive {:d}...'.format(float_id, dive_num))
                        
                        profile_data = dive_data.profile
                        
                        # TODO Check for "ghost" profiles (float did not descend)
                        
                        if dive_data.ascent.n > 0 and max(dive_data.ascent.pres) < 3:
                            continue
                            
                        if dive_data.descent.n > 0 and max(dive_data.descent.pres) < 3:
                            continue
                        
                        # Append profile data
                        
                        df_profile = pd.DataFrame(
                            {
                                'dive':   np.array([dive_num] * profile_data.n, dtype='int'),
                                'pres':   np.array(profile_data.pres, dtype='float'),
                                'temp':   np.array(profile_data.temp, dtype='float'),
                                'tcnd':   np.array(profile_data.tcnd, dtype='float'),
                                # dynamically corrected salinity wherever the float sent it
                                'saln':   np.where(np.isfinite(np.array(getattr(profile_data, 'saln_corr', [np.nan] * profile_data.n), dtype='float')),
                                                   np.array(getattr(profile_data, 'saln_corr', [np.nan] * profile_data.n), dtype='float'),
                                                   np.array(profile_data.saln, dtype='float')),
                                'saln_corr': np.array(getattr(profile_data, 'saln_corr', [np.nan] * profile_data.n), dtype='float'),
                                'dens':   np.array(profile_data.dens, dtype='float'),
                                'sigma0': np.array(profile_data.sigma0, dtype='float'),
                            }
                        )
                        float_aggregate_data['profile'] = AppendRows(float_aggregate_data['profile'], df_profile)
                        if profile_data.n > 0:
                            float_aggregate_data['summary']['end_of_dive'] = True
                    
                        # Get Summary data
                        
                        if not np.isnan(profile_data.pres).all():
                        
                            depth = np.nanmax(profile_data.pres)
                        
                            float_aggregate_data['summary']['profdepthsum'] = depth + float_aggregate_data['summary']['profdepthsum']
                        
                            if dive_num == dives[-1] and len(profile_data.pres) > 1:
                                float_aggregate_data['summary']['latest']['depth'] = np.nanmax([depth, float_aggregate_data['summary']['latest']['depth']])
                    
                    except Exception as exc:
                        
                        errstr = 'Failed to aggregate profile data for float {}, dive {}'.format(float_id, dive_num)
                        
                        if hasattr(args, 'halt') and args.halt:
                            raise Exception(errstr)
                        logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                    
                float_aggregate_data['profile'].sort_values('dive', ignore_index=True)
                
                # Aggregate pump data
                
                logger.debug('Aggregating pump data for float {:04d}...'.format(float_id))
                for dive_data in float_data.dives:
                    
                    dive_num = dive_data.dive_num
                    
                    try: 
                    
                        if(dive_num < 0):
                            continue
                        
                        logger.debug('Aggregating pump data for float {:04d}, dive {:d}...'.format(float_id, dive_num))
                        
                        pump_data = dive_data.pump
                        df_pump = pd.DataFrame(
                            {
                                'dive':   np.array([dive_num] * pump_data.n, dtype='int'),
                                'pres':   np.array(pump_data.pres, dtype='float'),
                                'time':   np.array(pump_data.time, dtype='float'),
                                'volt':   np.array(pump_data.volt, dtype='float'),
                                'curr':   np.array(pump_data.curr, dtype='float'),
                                'vac':    np.array(pump_data.vac, dtype='float'),
                                'power':  np.array(pump_data.power, dtype='float'),
                                'energy': np.array(pump_data.energy, dtype='float'),
                            }
                        )
                        float_aggregate_data['pump'] = AppendRows(float_aggregate_data['pump'], df_pump)
                    
                    except Exception as exc:
                        
                        errstr = 'Failed to aggregate pump data for float {}, dive {}'.format(float_id, dive_num)
                        
                        if hasattr(args, 'halt') and args.halt:
                            raise Exception(errstr)
                        logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                
                # Aggregate SBD data
                
                logger.debug('Aggregating SBD data for float {:04d}...'.format(float_id))
                for dive_data in float_data.dives: 
                    
                    dive_num = dive_data.dive_num
                
                    try:
                
                        logger.debug('Aggregating SBD data for float {:04d}, dive {:d}...'.format(float_id, dive_num))
                
                        # Generate dataframe entry
                    
                        sbd_data = dive_data.sbd
                        df_sbd = pd.DataFrame(
                            {
                                'dive':     np.array([dive_data.dive_num]*len(sbd_data), dtype='int'),
                                'dt_epoch': np.array([sbd.dt_epoch for sbd in sbd_data], dtype='int'),
                                'dt_str':   np.array([sbd.dt_str for sbd in sbd_data], dtype='str'),
                                'lat':      np.array([sbd.lat for sbd in sbd_data], dtype='float'),
                                'lon':      np.array([sbd.lon for sbd in sbd_data], dtype='float'),
                                'cep_km':   np.array([sbd.cep_km for sbd in sbd_data], dtype='float'),
                                'size_b':   np.array([sbd.size_b for sbd in sbd_data], dtype='float'),
                                'momsn':    np.array([sbd.momsn for sbd in sbd_data], dtype='int'),
                                'mtmsn':    np.array([sbd.mtmsn for sbd in sbd_data], dtype='int'),
                                'pid':      np.array([sbd.pid for sbd in sbd_data], dtype='int'),
                                
                            }
                        )
                        float_aggregate_data['sbd'] = AppendRows(float_aggregate_data['sbd'], df_sbd)

                        # SBD data by message type (SBT lines); absent from older dive JSON files
                        sbd_types = getattr(dive_data, 'sbd_types', None) or []
                        if sbd_types:
                            df_sbd_type = pd.DataFrame(
                                {
                                    'dive':    np.array([dive_num]*len(sbd_types), dtype='int'),
                                    'ids':     np.array([st.ids for st in sbd_types], dtype='str'),
                                    'name':    np.array([st.name for st in sbd_types], dtype='str'),
                                    'nblob':   np.array([st.nblob for st in sbd_types], dtype='int'),
                                    'size_b':  np.array([st.size_b for st in sbd_types], dtype='int'),
                                    'nvalues': np.array([st.nvalues for st in sbd_types], dtype='int'),
                                    'raw_b':   np.array([st.raw_b for st in sbd_types], dtype='int'),
                                }
                            )
                            float_aggregate_data['sbd_type'] = AppendRows(float_aggregate_data['sbd_type'], df_sbd_type)

                        # Iridium sessions without SBD data (SBE and SBF lines); absent from older
                        # dive JSON files
                        sessions = ([ ('empty', s) for s in (getattr(dive_data, 'sbd_empty', None) or []) ]
                                    + [ ('failed', s) for s in (getattr(dive_data, 'sbd_failed', None) or []) ])
                        if sessions:
                            df_sbd_session = pd.DataFrame(
                                {
                                    'dive':     np.array([dive_num]*len(sessions), dtype='int'),
                                    'dt_epoch': np.array([s.dt_epoch for _, s in sessions], dtype='int'),
                                    'dt_str':   np.array([s.dt_str for _, s in sessions], dtype='str'),
                                    'lat':      np.array([s.lat for _, s in sessions], dtype='float'),
                                    'lon':      np.array([s.lon for _, s in sessions], dtype='float'),
                                    'cep_km':   np.array([s.cep_km for _, s in sessions], dtype='float'),
                                    'momsn':    np.array([s.momsn for _, s in sessions], dtype='int'),
                                    'mtmsn':    np.array([s.mtmsn for _, s in sessions], dtype='int'),
                                    'status':   np.array([s.status for _, s in sessions], dtype='int'),
                                    'status_text': np.array([s.status_text for _, s in sessions], dtype='str'),
                                    'kind':     np.array([k for k, _ in sessions], dtype='str'),
                                }
                            ).sort_values('dt_epoch', kind='stable')
                            float_aggregate_data['sbd_session'] = AppendRows(float_aggregate_data['sbd_session'], df_sbd_session)

                        
                        # TODO Get summary data
                        
                        for sbd in sbd_data:
                            
                            # Get startup SBD (not of a reset in the field)
                            if dive_num < 0 and dive_num not in field_resets and sbd.dt_epoch > float_aggregate_data['summary']['startup']['sbd'].dt_epoch:
                                float_aggregate_data['summary']['startup']['sbd'] = sbd

                            # Get deployment SBD (not before the metadata launch time)
                            if dive_num >= 0 and sbd.dt_epoch > float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600 and sbd.dt_epoch >= deploy_min_epoch and (sbd.dt_epoch < float_aggregate_data['summary']['deployment']['sbd'].dt_epoch or float_aggregate_data['summary']['deployment']['sbd'].dt_epoch == -1):
                                float_aggregate_data['summary']['deployment']['sbd'] = sbd
                                
                            # Get latest SBD
                            if dive_num >= 0 and sbd.dt_epoch > float_aggregate_data['summary']['latest']['sbd'].dt_epoch:
                                float_aggregate_data['summary']['latest']['sbd'] = sbd
                                
                        if dive_num == dives[-1]:
                            float_aggregate_data['summary']['latest']['nsbd'] = len(df_sbd)
                            
                        
                        del sbd_data
                        
                        # for sbd in sbd_data:

                            # df_sbd = pd.DataFrame(
                                # {
                                    # 'dive':     np.array([dive_data.dive_num], dtype='int'),
                                    # 'dt_epoch': np.array([sbd.dt_epoch], dtype='int'),
                                    # 'dt_str':   np.array([sbd.dt_str], dtype='str'),
                                    # 'lat':      np.array([sbd.lat], dtype='float'),
                                    # 'lon':      np.array([sbd.lon], dtype='float'),
                                    # 'cep_km':   np.array([sbd.cep_km], dtype='float'),
                                    # 'size_b':   np.array([sbd.size_b], dtype='float'),
                                    # 'momsn':    np.array([sbd.momsn], dtype='int'),
                                    # 'mtmsn':    np.array([sbd.mtmsn], dtype='int'),
                                    # 'pid':      np.array([sbd.pid], dtype='int'),
                                    
                                # }
                            # )
                            # float_aggregate_data['sbd'] = pd.concat([float_aggregate_data['sbd'], df_sbd], ignore_index=True)
                
                    except Exception as exc:
                        
                        errstr = 'Failed to aggregate SBD data for float {}, dive {}'.format(float_id, dive_num)
                        
                        if hasattr(args, 'halt') and args.halt:
                            raise Exception(errstr)
                        logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                        
                # Aggregate surface data
                
                logger.debug('Aggregating surface data for float {:04d}...'.format(float_id))
                for dive_data in float_data.dives:
                    
                    dive_num = dive_data.dive_num
                    
                    try: 
                        
                        if(dive_num < 0):
                            continue
                        
                        logger.debug('Aggregating surface data for float {:04d}, dive {:d}...'.format(float_id, dive_num))
                        
                        surface_data = dive_data.surface

                        # Surface pressure offset correction (PRC line); NaN if not valid, or for
                        # JSON files written before it was parsed.
                        pres_corr = getattr(surface_data, 'pres_correction', np.nan) \
                            if getattr(surface_data, 'pres_correction_valid', False) else np.nan

                        df_profile = pd.DataFrame(
                            {
                                'dive':             np.array([dive_data.dive_num] * surface_data.n, dtype='int'),
                                'dt_epoch':         np.array(surface_data.dt_epoch, dtype='float'),
                                'dt_ref_delta_sec': np.array(surface_data.dt_ref_delta_sec, dtype='float'),
                                'dt_str':           np.array(surface_data.dt_str, dtype='str'),
                                'pres':             np.array(surface_data.pres, dtype='float'),
                                'temp':             np.array(surface_data.temp, dtype='float'),
                                'pres_corr':        np.array([pres_corr] * surface_data.n, dtype='float'),
                            }
                        )
                        float_aggregate_data['surface'] = AppendRows(float_aggregate_data['surface'], df_profile)
                        if dive_data.dive_num >= 0 and surface_data.n > 0:
                            float_aggregate_data['summary']['end_of_dive'] = True
                        
                        # Append NaNs to separate dives
                        
                        df_profile = pd.DataFrame(
                            {
                                'dive':             np.array([dive_data.dive_num], dtype='int'),
                                'dt_epoch':         np.array([np.nan], dtype='float'),
                                'dt_ref_delta_sec': np.array([np.nan], dtype='float'),
                                'dt_str':           np.array([np.nan], dtype='str'),
                                'pres':             np.array([np.nan], dtype='float'),
                                'temp':             np.array([np.nan], dtype='float'),
                                'pres_corr':        np.array([np.nan], dtype='float'),
                            }
                        )
                        float_aggregate_data['surface'] = AppendRows(float_aggregate_data['surface'], df_profile)
                        
                    except Exception as exc:
                        
                        errstr = 'Failed to aggregate surface data for float {}, dive {}'.format(float_id, dive_num)
                        
                        if hasattr(args, 'halt') and args.halt:
                            raise Exception(errstr)
                        logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                           
                # TODO Aggregate wave data
                
                logger.debug('Aggregating wave data for float {:04d}...'.format(float_id))

                wave_times = {}                 # dive -> time of its surface fix, for WaveQcFloat
                for dive_data in float_data.dives:
                    
                    dive_num = dive_data.dive_num
                    
                    try:
                    
                        if(dive_num < 0):
                            continue
                    
                        if not hasattr(dive_data, 'wave'):
                            continue
                            
                        logger.debug('Aggregating wave data for float {:04d}, dive {:d}...'.format(float_id, dive_num))
                        
                        wave_data = dive_data.wave
                        
                        if wave_data.slen < 1:
                            continue
                        
                        df_wave = pd.DataFrame(
                            {
                                'dive':         np.array([dive_num], dtype='int'),
                                'mwd':          np.array([wave_data.mwd], dtype='int' if np.isfinite(wave_data.mwd) else 'float'),
                                'declination':  np.array([getattr(wave_data, 'declination', np.nan)], dtype='float'),
                                'direction_ref': np.array([getattr(wave_data, 'direction_ref', 'magnetic')], dtype='str'),
                                'period_peak':  np.array([wave_data.period_peak], dtype='float'),
                                'period_avg':   np.array([wave_data.period_avg], dtype='float'),
                                'period_zero':  np.array([wave_data.period_zero], dtype='float'),
                                'swh':          np.array([wave_data.swh], dtype='float'),
                                'slen':         np.array([wave_data.slen], dtype='int'),
                                'fe_hz':        np.array([WaveSampleRate(wave_data)], dtype='float'),
                                'qc_flag':      np.array([getattr(wave_data, 'qc_flag', 'good')], dtype='object'),
                                'qc_reasons':   np.array([';'.join(getattr(wave_data, 'qc_reasons', []))], dtype='object'),
                            }
                        )
                        fix = dive_data.SurfaceFix() if hasattr(dive_data, 'SurfaceFix') else None
                        wave_times[dive_num] = fix.dt_epoch if fix is not None else np.nan
                        float_aggregate_data['wave'] = AppendRows(float_aggregate_data['wave'], df_wave)
                        
                        n_freq = len(wave_data.freq)
                        def spectrum(name, dtype='float'):
                            v = np.asarray(getattr(wave_data, name, []), dtype='float')
                            if len(v) != n_freq:
                                logger.debug('Wave {} of float {}, dive {}: {} values for {} frequencies'.format(
                                    name, float_id, dive_num, len(v), n_freq))
                                v = np.full(n_freq, np.nan)
                            if dtype == 'int' and np.isfinite(v).all():
                                return v.astype('int')
                            return v
                        df_wave_spectra = pd.DataFrame(
                            {
                                'dive':     np.array([dive_num]*n_freq, dtype='int'),
                                'freq':     np.array(wave_data.freq, dtype='float'),
                                'Szz_g':    spectrum('Szz_g'),
                                'Syy_g':    spectrum('Syy_g'),
                                'Sxx_g':    spectrum('Sxx_g'),
                                'Cxy_g':    spectrum('Cxy_g'),
                                'Qzx_g':    spectrum('Qzx_g'),
                                'Qzy_g':    spectrum('Qzy_g'),
                                'Szz':      spectrum('Szz'),
                                'Syy':      spectrum('Syy'),
                                'Sxx':      spectrum('Sxx'),
                                'Cxy':      spectrum('Cxy'),
                                'Qzx':      spectrum('Qzx'),
                                'Qzy':      spectrum('Qzy'),
                                'a0':       spectrum('a0'),
                                'a1':       spectrum('a1'),
                                'a2':       spectrum('a2'),
                                'b1':       spectrum('b1'),
                                'b2':       spectrum('b2'),
                                'r1':       spectrum('r1'),
                                'r2':       spectrum('r2'),
                                'theta1':   spectrum('theta1', 'int'),
                                'theta2':   spectrum('theta2', 'int'),
                            }
                        )
                        float_aggregate_data['wave_spectra'] = AppendRows(float_aggregate_data['wave_spectra'], df_wave_spectra)
                        
                    
                    except Exception as exc:
                    
                        errstr = 'Failed to aggregate wave data for float {}, dive {}'.format(float_id, dive_num)
                        
                        if hasattr(args, 'halt') and args.halt:
                            raise Exception(errstr)
                        logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                
                float_aggregate_data['wave_spectra'] = float_aggregate_data['wave_spectra'].sort_values(['dive', 'freq'], ignore_index=True)

                try:
                    WaveQcFloat(float_aggregate_data['wave'], float_aggregate_data['wave_spectra'], wave_times)
                    rejected = WaveQcReject(float_aggregate_data['wave'], float_aggregate_data['wave_spectra'])
                    if rejected:
                        logger.debug('Wave spectra of float {} rejected by the float-level checks: dives {}'.format(
                            float_id, ', '.join(str(d) for d in rejected)))
                except Exception as exc:
                    errstr = 'Failed to quality-check the wave spectra of float {}'.format(float_id)
                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))

                   
                if (len(float_aggregate_data['wave']) < 1) or (len(float_aggregate_data['wave_spectra']) < 1):
                
                    float_aggregate_data.pop('wave', None)
                    float_aggregate_data.pop('wave_spectra', None)

                # Aggregate microstructure (MAPLe) data of micro-ALTO floats: one row per spectra record
                # of each channel, and the band definitions of each channel and dive

                rows_ms, rows_ms_bands = [], []
                for dive_data in float_data.dives:
                    dive_num = dive_data.dive_num
                    ms = getattr(dive_data, 'microstructure', None)
                    if dive_num < 0 or ms is None:
                        continue
                    try:
                        for c in ms.channels:
                            n_band = len(c.band_freq)
                            for r in range(len(c.spec)):
                                spec = list(c.spec[r])[:n_band] + [np.nan] * max(0, n_band - len(c.spec[r]))
                                row = {
                                    'dive': dive_num, 'ch': c.ch, 'name': c.name, 'ridx': r,
                                    'dt_epoch': c.spec_dt_epoch[r] if r < len(c.spec_dt_epoch) else np.nan,
                                    'pres': c.spec_pres[r] if r < len(c.spec_pres) else np.nan,
                                    'sigvar': c.sigvar[r] if r < len(c.sigvar) else np.nan,
                                    }
                                row.update({'S{}'.format(b): spec[b] for b in range(n_band)})
                                rows_ms.append(row)
                            for b in range(n_band):
                                rows_ms_bands.append({
                                    'dive': dive_num, 'ch': c.ch, 'name': c.name, 'band': b,
                                    'freq': c.band_freq[b], 'f_lo': c.band_f_lo[b], 'f_hi': c.band_f_hi[b],
                                    })
                    except Exception as exc:
                        errstr = 'Failed to aggregate microstructure data for float {}, dive {}'.format(float_id, dive_num)
                        if hasattr(args, 'halt') and args.halt:
                            raise Exception(errstr)
                        logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                if rows_ms:
                    float_aggregate_data['microstructure'] = pd.DataFrame(rows_ms).astype({'dive': 'int', 'ch': 'int', 'ridx': 'int'})
                    float_aggregate_data['microstructure_bands'] = pd.DataFrame(rows_ms_bands)
                    
                           
                # Listing fill values become NaN before anything is derived or plotted

                RemoveFillValues(float_id, float_aggregate_data)

                # Post process -- get dive/profile positions and date/times
                
                logger.debug('Processing profile positions for float {:04d}...'.format(float_id))
                try: 
                    for dive_num in sorted([dive_data.dive_num for dive_data in float_data.dives]):
                    
                        logger.debug('Processing profile position for float {:04d}, dive {}...'.format(float_id, dive_num))
                        
                        try: 
                        
                            df_dive_gps = float_aggregate_data['gps'][ (float_aggregate_data['gps']['dive'] == dive_num)
                                                                         & float_aggregate_data['gps']['valid'].astype(bool)
                                                                         & ((float_aggregate_data['gps']['idx'] == 0) 
                                                                            | (float_aggregate_data['gps']['idx'] == 2))
                                                                         & (float_aggregate_data['gps']['dt_epoch'] > 0) ]
                            
                            if len(df_dive_gps) > 0: 
                                df_dive_pos = pd.DataFrame(
                                    {
                                        'dive':     np.array([dive_num], dtype='int'),
                                        'dt_epoch': np.array(df_dive_gps['dt_epoch'].values[0], dtype='int'),
                                        'dt_str':   np.array(df_dive_gps['dt_str'].values[0], dtype='str'),
                                        'lat':      np.array(df_dive_gps['lat'].values[0], dtype='float'),
                                        'lon':      np.array(df_dive_gps['lon'].values[0], dtype='float'),
                                        'cep_km':   np.array(df_dive_gps['cep_km'].values[0], dtype='float'),
                                        'src':      np.array(['gps'], dtype='str'),
                                    }
                                )
                                
                                float_aggregate_data['profile_position'] = AppendRows(float_aggregate_data['profile_position'], df_dive_pos)
                                
                                continue
                            
                            df_dive_gps = float_aggregate_data['gps'][ (float_aggregate_data['gps']['dive'] == (dive_num + 1))
                                                                         & float_aggregate_data['gps']['valid'].astype(bool)
                                                                         & (float_aggregate_data['gps']['idx'] == 1)
                                                                         & (float_aggregate_data['gps']['dt_epoch'] > 0) ]
                            
                            if len(df_dive_gps) > 0: 
                                df_dive_pos = pd.DataFrame(
                                    {
                                        'dive':     np.array([dive_num], dtype='int'),
                                        'dt_epoch': np.array(df_dive_gps['dt_epoch'].values[0], dtype='int'),
                                        'dt_str':   np.array(df_dive_gps['dt_str'].values[0], dtype='str'),
                                        'lat':      np.array(df_dive_gps['lat'].values[0], dtype='float'),
                                        'lon':      np.array(df_dive_gps['lon'].values[0], dtype='float'),
                                        'cep_km':   np.array(df_dive_gps['cep_km'].values[0], dtype='float'),
                                        'src':      np.array(['gps'], dtype='str'),
                                    }
                                )
                                
                                float_aggregate_data['profile_position'] = AppendRows(float_aggregate_data['profile_position'], df_dive_pos)
                        
                        except Exception as exc:
                            
                            errstr = 'Failed to get profile position for float {}, dive {}'.format(float_id, dive_num)
                            if hasattr(args, 'halt') and args.halt:
                                raise Exception(errstr)
                            logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                except Exception as exc:
                        
                    errstr = 'Failed to get profile positions for float {}'.format(float_id)
                    
                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                    
                
                # Post Process - Get date/times for profiles with no GPS
                
                for dive_num in [x.dive_num for x in float_data.dives]:
                    df_dive_pos = float_aggregate_data['profile_position'][float_aggregate_data['profile_position']['dive'] == dive_num]
                
                    if len(df_dive_pos) == 0:
                        df_eng = float_aggregate_data['engineering'][float_aggregate_data['engineering']['dive'] == dive_num]
                        
                        if df_eng['surface_dt_epoch'].values[0] > 0:
                        
                            df_dive_pos = pd.DataFrame(
                                {
                                    'dive':     np.array([dive_num], dtype='int'),
                                    'dt_epoch': np.array([df_eng['surface_dt_epoch'].values[0]], dtype='int'),
                                    'dt_str':   np.array([df_eng['surface_dt_str'].values[0]], dtype='str'),
                                    'lat':      np.array([np.nan], dtype='float'),
                                    'lon':      np.array([np.nan], dtype='float'),
                                    'cep_km':   np.array([np.nan], dtype='float'),
                                    'src':      np.array(['none'], dtype='str'),
                                }
                            )
                            
                            float_aggregate_data['profile_position'] = AppendRows(float_aggregate_data['profile_position'], df_dive_pos)
                            continue
                
                float_aggregate_data['profile_position'] = float_aggregate_data['profile_position'].sort_values('dt_epoch', ignore_index=True)
                
                # Post Process - Generate composite Iridium Positions
                try: 
                
                    composite_positions = []
                
                    # Iterate over SBD messages
                
                    for dive_data in float_data.dives:
                        
                        for sbd in dive_data.sbd:
                        
                            if not sbd.is_valid():
                                continue
                        
                            new_cpos = True
                        
                            # If message falls within CPOS_SPAN_SECONDS/2 seconds of existing composite position, add message to existing composite position
                            
                            for cpos in composite_positions:
                            
                                if (sbd.dt_epoch > ((cpos.dt_epoch_max + cpos.dt_epoch_min)/2 - CPOS_SPAN_SECONDS/2)) and (sbd.dt_epoch < ((cpos.dt_epoch_max + cpos.dt_epoch_min)/2 + CPOS_SPAN_SECONDS/2)):
                                
                                    cpos.add_position(sbd, compute = False)
                                    
                                    new_cpos = False
                                    continue
                                    
                            # Otherwise, create new composite position
                            
                            if new_cpos:
                            
                                composite_positions.append(CompositePosition(pos = sbd, compute = False))
                                
                    # Process composite positions
                    
                    for cpos in composite_positions:
                    
                        # Compute weighted averages of composite positions
                    
                        cpos.compute()
                        
                        # Find corresponding profile position (nearest)
                                    
                        # ppos = float_aggregate_data['profile_position'][np.abs(float_aggregate_data['profile_position']['dt_epoch'] - cpos.dt_epoch) < CPOS_SPAN_SECONDS/2]
                        df_nearest_pos = float_aggregate_data['profile_position'][float_aggregate_data['profile_position']['dt_epoch'].astype(np.double).sub(cpos.dt_epoch).abs() <= CPOS_SPAN_SECONDS]
                        
                        if len(df_nearest_pos) < 1: 
                            continue # No corresponding profile position    
                        
                        ppos = df_nearest_pos.loc[[df_nearest_pos['dt_epoch'].astype(np.double).sub(cpos.dt_epoch).abs().idxmin()]]
                    
                        # Assign dive numbers to composite positions 
                        
                        cpos.dive = ppos['dive'].values[0]
                        
                        # Assign composite position to dive without position
                            
                        if not cpos.is_valid() or cpos.cep_km > CPOS_MAX_CEP_KM:
                            continue # Error too large
                        
                        float_aggregate_data['profile_position'].loc[
                                (float_aggregate_data['profile_position']['dive'] == cpos.dive ) & ( float_aggregate_data['profile_position']['lat'].isna() | float_aggregate_data['profile_position']['lon'].isna()),
                                ['dt_epoch','dt_str','lat','lon','cep_km','src']] = [cpos.dt_epoch, cpos.dt_str, cpos.lat, cpos.lon, cpos.cep_km, 'iridium']
                
                    # Generate aggregate Iridium positions:
                    
                    df_iridium_pos = pd.DataFrame(
                        {
                            'dive':         np.array([cpos.dive for cpos in composite_positions], dtype='float'),
                            'dt_epoch':     np.array([cpos.dt_epoch for cpos in composite_positions], dtype='int'),
                            'dt_str':       np.array([cpos.dt_str for cpos in composite_positions], dtype='str'),
                            'dt_min_epoch': np.array([cpos.dt_epoch_min for cpos in composite_positions], dtype='int'),
                            'dt_min_str':   np.array([DateTime().dt_from_epoch(cpos.dt_epoch_min).dt_str for cpos in composite_positions], dtype='str'),
                            'dt_max_epoch': np.array([cpos.dt_epoch_max for cpos in composite_positions], dtype='int'),
                            'dt_max_str':   np.array([DateTime().dt_from_epoch(cpos.dt_epoch_max).dt_str for cpos in composite_positions], dtype='str'),
                            'lat':          np.array([cpos.lat for cpos in composite_positions], dtype='float'),
                            'lon':          np.array([cpos.lon for cpos in composite_positions], dtype='float'),
                            'cep_km':       np.array([cpos.cep_km for cpos in composite_positions], dtype='float'),
                            'num_pos':      np.array([cpos.num_pos for cpos in composite_positions], dtype='int'),
                        }
                    )
                    float_aggregate_data['iridium_position'] = AppendRows(float_aggregate_data['iridium_position'], df_iridium_pos)
                
                    float_aggregate_data['iridium_position'] = float_aggregate_data['iridium_position'].sort_values('dt_epoch', ignore_index=True)
               
                except Exception as exc:
                
                    errstr = 'Failed to generate composite Iridium Positions for float {}.'.format(float_id)
                    
                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                    
                # Post Process - Generate submerged and suface displacements
                
                logger.debug('Processing displacements for float {:04d}...'.format(float_id))
                try:
    
                    # Group GPS data by dive number
    
                    float_dives_gps = dict()
                    for dive_data in float_data.dives:
                        float_dives_gps[dive_data.dive_num] = dive_data.gps
                    
                    # Iterate over dives
                
                    for dive in range(1, max(float_dives_gps.keys()) + 1):
                    
                        gps1, gps2, gps3 = None, None, None

                        
                        # Get gps data for current dive
                        
                        if dive in float_dives_gps.keys():
                            
                            for gps_data in float_dives_gps[dive]:

                                if not gps_data.is_valid():     # e.g. rejected for its submerged speed
                                    continue
                                if gps_data.idx == 1:
                                    
                                    gps1 = gps_data
                                    
                                elif gps_data.idx == 2: 
                                
                                    gps2 = gps_data
                        
                        # Get gps data for next dive
                        
                        if dive + 1 in float_dives_gps.keys():
                        
                            for gps_data in float_dives_gps[dive + 1]:

                                if gps_data.idx == 1 and gps_data.is_valid():
                                    
                                    gps3 = gps_data
                                    break
                        
                        # Compute submerged displacement
                        
                        if (gps1 is not None) and (gps2 is not None) and (gps2.dt_epoch > gps1.dt_epoch):
                        
                            vec = PositionVector(pos1 = gps1, pos2 = gps2, compute = True)
                            
                            df_displacement_submerged =  pd.DataFrame({
                                'dive':             np.array([dive],   dtype='int'),
                                'azi':              np.array([vec.azi], dtype='float'),
                                'dist_m':           np.array([vec.dist_m], dtype='float'),
                                'duration_s':       np.array([vec.duration_s], dtype='float'),
                                'speed_mps':        np.array([vec.speed_mps], dtype='float'),
                                'pos1_dt_epoch':    np.array([vec.pos1.dt_epoch], dtype='int'),
                                'pos1_dt_str':      np.array([vec.pos1.dt_str], dtype='str'),
                                'pos1_lat':         np.array([vec.pos1.lat], dtype='float'),
                                'pos1_lon':         np.array([vec.pos1.lon], dtype='float'),
                                'pos2_dt_epoch':    np.array([vec.pos2.dt_epoch], dtype='int'),
                                'pos2_dt_str':       np.array([vec.pos2.dt_str], dtype='str'),
                                'pos2_lat':         np.array([vec.pos2.lat], dtype='float'),
                                'pos2_lon':          np.array([vec.pos2.lon], dtype='float'),
                                })
                        
                        else:
                        
                            df_displacement_submerged =  pd.DataFrame({
                                'dive':             np.array([dive],   dtype='int'),
                                'azi':              np.array([np.nan], dtype='float'),
                                'dist_m':           np.array([np.nan], dtype='float'),
                                'duration_s':       np.array([np.nan], dtype='float'),
                                'speed_mps':        np.array([np.nan], dtype='float'),
                                'pos1_dt_epoch':    np.array([-1], dtype='int'),
                                'pos1_dt_str':      np.array([''], dtype='str'),
                                'pos1_lat':         np.array([np.nan], dtype='float'),
                                'pos1_lon':         np.array([np.nan], dtype='float'),
                                'pos2_dt_epoch':    np.array([-1], dtype='int'),
                                'pos2_dt_str':      np.array([''], dtype='str'),
                                'pos2_lat':         np.array([np.nan], dtype='float'),
                                'pos2_lon':         np.array([np.nan], dtype='float'),
                                })
                                
                        # Compute surface dispacement
                        
                        if (gps2 is not None) and (gps3 is not None) and (gps3.dt_epoch > gps2.dt_epoch):
                        
                            vec = PositionVector(pos1 = gps2, pos2 = gps3, compute = True)
                            
                            df_displacement_surface =  pd.DataFrame({
                                'dive':             np.array([dive],   dtype='int'),
                                'azi':              np.array([vec.azi], dtype='float'),
                                'dist_m':           np.array([vec.dist_m], dtype='float'),
                                'duration_s':       np.array([vec.duration_s], dtype='float'),
                                'speed_mps':        np.array([vec.speed_mps], dtype='float'),
                                'pos1_dt_epoch':    np.array([vec.pos1.dt_epoch], dtype='int'),
                                'pos1_dt_str':      np.array([vec.pos1.dt_str], dtype='str'),
                                'pos1_lat':         np.array([vec.pos1.lat], dtype='float'),
                                'pos1_lon':         np.array([vec.pos1.lon], dtype='float'),
                                'pos2_dt_epoch':    np.array([vec.pos2.dt_epoch], dtype='int'),
                                'pos2_dt_str':       np.array([vec.pos2.dt_str], dtype='str'),
                                'pos2_lat':         np.array([vec.pos2.lat], dtype='float'),
                                'pos2_lon':          np.array([vec.pos2.lon], dtype='float'),
                                })
                                
                        else:
                        
                            df_displacement_surface =  pd.DataFrame({
                                'dive':             np.array([dive],   dtype='int'),
                                'azi':              np.array([np.nan], dtype='float'),
                                'dist_m':           np.array([np.nan], dtype='float'),
                                'duration_s':       np.array([np.nan], dtype='float'),
                                'speed_mps':        np.array([np.nan], dtype='float'),
                                'pos1_dt_epoch':    np.array([-1], dtype='int'),
                                'pos1_dt_str':      np.array([''], dtype='str'),
                                'pos1_lat':         np.array([np.nan], dtype='float'),
                                'pos1_lon':         np.array([np.nan], dtype='float'),
                                'pos2_dt_epoch':    np.array([-1], dtype='int'),
                                'pos2_dt_str':      np.array([''], dtype='str'),
                                'pos2_lat':         np.array([np.nan], dtype='float'),
                                'pos2_lon':         np.array([np.nan], dtype='float'),
                                })                       

                        float_aggregate_data['displacement_submerged'] = AppendRows(float_aggregate_data['displacement_submerged'], df_displacement_submerged)
                        float_aggregate_data['displacement_surface'] = AppendRows(float_aggregate_data['displacement_surface'], df_displacement_surface)

                except Exception as exc:
                
                    errstr = 'Failed to generate displacements for float {}.'.format(float_id)
                    
                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                
                # Post process - Generate Cycle Timings
                
                try:
                
                    logger.debug('Processing cycle timings for float {:04d}...'.format(float_id))
                    
                    df_eng = float_aggregate_data['engineering']
                
                    previous_surface_duration = 0
                    
                    for dive_num in sorted([dive_data.dive_num for dive_data in float_data.dives]):
                    
                        logger.debug('Processing cycle timings for float {:04d}, dive {}...'.format(float_id, dive_num))
                    
                        ascent_duration = 0.;
                        descent_duration = 0.;
                        drift_duration = 0.;
                        surface_duration = 0.;
                        total_duration = 0.;
                    
                        ascent_dt = DateTime()
                        descent_dt = DateTime()
                        drift_dt = DateTime()
                        surface_dt = DateTime()
                        next_dive_descent_dt = DateTime()
                        
                        # Get cycle phase times from engineering data
                        
                        df_eng = float_aggregate_data['engineering'][float_aggregate_data['engineering']['dive'] == dive_num]
                        
                        if len(df_eng) > 0:
                            
                            ascent_dt.dt_from_epoch(df_eng['ascent_dt_epoch'].values[0])
                            descent_dt.dt_from_epoch(df_eng['descent_dt_epoch'].values[0])
                            drift_dt.dt_from_epoch(df_eng['drift_dt_epoch'].values[0])
                            surface_dt.dt_from_epoch(df_eng['surface_dt_epoch'].values[0])
                        
                        df_eng = float_aggregate_data['engineering'][float_aggregate_data['engineering']['dive'] == (dive_num + 1)]
                        
                        if len(df_eng) > 0:
                        
                            next_dive_descent_dt.dt_from_epoch(df_eng['descent_dt_epoch'].values[0])
                            
                        # TODO if engineering not available, get time from ascent/descent time-series
                        
                        # Calculate cycle phase durations - descent                     
                        
                        if descent_dt.is_valid() and drift_dt.is_valid():
                        
                            descent_duration = drift_dt.dt_epoch - descent_dt.dt_epoch
                            
                        if descent_duration > 0 and descent_duration < 864000: # 10 days
                        
                            total_duration = total_duration + descent_duration
                        
                        else:
                        
                            descent_duration = np.nan
                        
                        # Calculate cycle phase durations - drift                     
                        
                        if drift_dt.is_valid() and ascent_dt.is_valid():
                        
                            drift_duration = ascent_dt.dt_epoch - drift_dt.dt_epoch
                        
                        if drift_duration > 0 and drift_duration < 3456000: # 40 days
                        
                            total_duration = total_duration + drift_duration
                        
                        else:
                        
                            drift_duration = np.nan

                        # Calculate cycle phase durations - ascent  

                        if ascent_dt.is_valid() and surface_dt.is_valid():
                        
                            ascent_duration = surface_dt.dt_epoch - ascent_dt.dt_epoch
 
                        if ascent_duration > 0 and ascent_duration < 864000: # 10 days
                        
                            total_duration = total_duration + ascent_duration
                        
                        else:
                        
                            ascent_duration = np.nan

                        # Calculate cycle phase durations - surface  

                        
                        if surface_dt.is_valid() and next_dive_descent_dt.is_valid():
                        
                            surface_duration = next_dive_descent_dt.dt_epoch - surface_dt.dt_epoch
                            
                        if surface_duration > 0 and surface_duration < 864000: # 1 day
                        
                            total_duration = total_duration + surface_duration
                        
                        else:
                        
                            surface_duration = np.nan


                        # Generate dataframe entry

                        df_ct = pd.DataFrame({
                            'dive': np.array([dive_num], dtype='int'),
                            'ascent_dt_epoch': np.array([ascent_dt.dt_epoch], dtype='int'),
                            'ascent_dt_str': np.array([ascent_dt.dt_str], dtype='str'),
                            'ascent_duration_s': np.array([ascent_duration], dtype='float'),

                            'descent_dt_epoch': np.array([descent_dt.dt_epoch], dtype='int'),
                            'descent_dt_str': np.array([descent_dt.dt_str], dtype='str'),
                            'descent_duration_s': np.array([descent_duration], dtype='float'),
                            
                            'drift_dt_epoch': np.array([drift_dt.dt_epoch], dtype='int'),
                            'drift_dt_str': np.array([drift_dt.dt_str], dtype='str'),
                            'drift_duration_s': np.array([drift_duration], dtype='float'),
                            
                            'surface_dt_epoch': np.array([surface_dt.dt_epoch], dtype='int'),
                            'surface_dt_str': np.array([surface_dt.dt_str], dtype='str'),
                            'surface_duration_s': np.array([surface_duration], dtype='float'),
                            
                            'total_duration_s': np.array([total_duration], dtype='float'),
                            
                            })    
                            
                        float_aggregate_data['cycle_timing'] = AppendRows(float_aggregate_data['cycle_timing'], df_ct)
                
                        # Summary data
                        
                        if dive_num == dives[-1] and not np.isnan(descent_duration) and not np.isnan(ascent_duration):
                        
                            float_aggregate_data['summary']['latest']['duration'] = int(total_duration + previous_surface_duration)
                        
                        elif not np.isnan(surface_duration):
                        
                            previous_surface_duration = surface_duration
                
                
                except Exception as exc:
                
                    errstr = 'Failed to generate cycle timings for float {}.'.format(float_id)

                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))

                # No startup outside the resets in the field (their latest sessions are resets): the
                # startup is the latest earlier session that is not one, before the first dive
                try:
                    if float_aggregate_data['summary']['startup']['sbd'].dt_epoch == -1:
                        StartupFromSessions(float_data, float_aggregate_data['summary'])
                except Exception as exc:
                    logger.error('Failed to take the startup of float {} from its earlier sessions ({}: {})'.format(
                        float_id, type(exc).__name__, exc))

                # Estimated energy use per dive (needs the cycle timings)

                try:
                    float_aggregate_data['energy'] = EnergyEstimates(float_aggregate_data, float_id)
                except Exception as exc:
                    errstr = 'Failed to estimate energy use for float {}.'.format(float_id)
                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))


                # TODO Post Process - Get summary data
                
               
                
                
                
                float_aggregate_data['summary']['latest']['cycle'] = dives[-1] 
                
                if float_aggregate_data['summary']['latest']['sbd'].is_valid():
                
                    if float_aggregate_data['summary']['deployment']['sbd'].is_valid():
                    
                        float_aggregate_data['summary']['age'] = float_aggregate_data['summary']['latest']['sbd'].dt_epoch - float_aggregate_data['summary']['deployment']['sbd'].dt_epoch
                        
                    elif float_aggregate_data['summary']['deployment']['gps'].is_valid():
                    
                        float_aggregate_data['summary']['age'] = float_aggregate_data['summary']['latest']['sbd'].dt_epoch - float_aggregate_data['summary']['deployment']['gps'].dt_epoch
                    
                float_aggregate_data['summary']['latest']['depth'] = float(round(float_aggregate_data['summary']['latest']['depth'], 1))
                float_aggregate_data['summary']['profdepthsum'] = float(round(float_aggregate_data['summary']['profdepthsum'], 1))
                # deepest valid pressure of dives 0 and later (descent, drift, ascent, profile, pump);
                # the summary page lists a float only once it went below DIVE_MIN_PRES on such a dive
                max_dive_pres = -999.0
                for key in ['descent', 'drift', 'ascent', 'profile', 'pump']:
                    df_key = float_aggregate_data.get(key)
                    if isinstance(df_key, pd.DataFrame) and len(df_key) and 'dive' in df_key and 'pres' in df_key:
                        pres = pd.to_numeric(df_key['pres'][pd.to_numeric(df_key['dive'], errors = 'coerce') >= 0], errors = 'coerce').astype(np.double)
                        if np.isfinite(pres).any():
                            max_dive_pres = max(max_dive_pres, float(np.nanmax(pres[np.isfinite(pres)])))
                float_aggregate_data['summary']['max_dive_pres'] = float(round(max_dive_pres, 1))
                
                
                # Save float aggregate data to map:
    
                float_aggregate_map[float_id] = float_aggregate_data
                    
            except Exception as exc:
                
                errstr = 'Failed to aggregate data for float {}'.format(float_id)
                if hasattr(args, 'halt') and args.halt:
                    raise Exception(errstr)
                logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
        
    except:
        raise Exception('Failed to aggregate dive data.')    
    
def ProcessDirectory(dpath):
    """Read the included JSON files in a directory into float_map, unless none has changed.

    Collects the files in dpath that match an --include (-i) regex (all files without -i) and,
    with --recursive (-r), first processes the subdirectories that match no --exclude (-x) regex.
    If the directory holds a .lastprocessed file and no collected file is newer than the
    modification time stored in it, the directory is skipped (unless --force, -f); an unreadable
    .lastprocessed file is logged and the directory processed. Otherwise each file is read with
    ProcessJsonListingFile, and the newest modification time of the files read is queued in
    lastprocessed_pending, to be written by WriteLastProcessedFiles once all output is written.
    Errors are logged and swallowed unless --halt-on-error (-H) is given.

    Args:
        dpath: Directory path; backslashes are converted to forward slashes.
    """

    dpath = re.sub('\\\\', '/', dpath)
    
    try: 
    
        process_files = True
    
        # Check directory:
        if not os.path.exists(dpath) or not os.path.isdir(dpath):
            logger.error('Invalid path: ' + dpath)
            return
        
        # Check if directory is empty
        if len(os.listdir(dpath)) == 0:
            logger.debug('Ignoring empty directory: ' + dpath)
            # total_empty_dirs += 1
            return
            
        logger.debug('Processing directory: ' + dpath + ' ...')
            
        # Process files and subdirectories and generate file list; the JSON files of earlier
        # startup sessions (STARTUP_SESSION_JSON) are collected apart, whatever -i says
        file_list = [] 
        session_list = []
        for child in sorted(os.listdir(dpath)):
        
            fpath_child = re.sub('\\\\', '/', os.path.join(dpath, child))
            
            # Process subdirectories
            if os.path.isdir(fpath_child):
                if args.recursive:
                
                    # Check exclusions
                    if args.exclude is not None and len(args.exclude):
                        exclude = False
                        
                        for re_exclude in args.exclude:
                            if re.search(re_exclude, fpath_child):
                                exclude = True
                                break
                            
                        if exclude:
                            logger.debug('Ignoring directory excluded by REGEX: ' + fpath_child + ' ...')
                            continue
                        
                        del re_exclude
                        del exclude
                
                    ProcessDirectory(fpath_child)
                else:
                    logger.debug('Ignoring directory: ' + fpath_child)
                continue;
                
            # Check file 
            if not os.path.isfile(fpath_child):
                logger.warning('Not file or directory: ' + fpath_child)
                continue
            
            if STARTUP_SESSION_JSON.search(fpath_child):
                session_list.append(fpath_child)
                continue

            # Check inclusions
            if args.include is not None and len(args.include):
                include = False
                for re_include in args.include:
                    if re.search(re_include, fpath_child):
                        include = True
                        break
                if not include:
                    logger.debug('Ignoring file not included by REGEX: ' + fpath_child + ' ...')
                    continue
            
            # TODO Check exclusions
            
            # Add valid file to file list
            file_list.append(fpath_child)
        
        # Check if directory contains lastprocessed file
        process_files = True
        lproc = 0
        fpath_lproc = re.sub('\\\\', '/', os.path.join(dpath, '.lastprocessed'))
        if os.path.isfile(fpath_lproc) and len(file_list) > 0 and not (hasattr(args, 'force') and args.force):
        
            process_files = False
        
            try: 
            
                # Read file lastprocessed file
                try: 
                    with open(fpath_lproc, 'r', encoding='utf-8') as file:
                        lproc = float(file.read())
                except:
                    raise Exception('Failed to read file: ' + fpath_lproc)
                    
                # Check if any files are newer
                for fpath_child in file_list + session_list:
                    if os.path.getmtime(fpath_child) > lproc:
                        process_files = True
                        break
            
            except Exception as exc:
                errstr = 'Failed to process lastprocessed file: ' + fpath_lproc
                
                if hasattr(args, 'halt') and args.halt:
                    raise Exception(errstr)
                logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                
                process_files = True
                    
        if not process_files:
            logger.debug('Ignoring directory with no new files: ' + dpath)
            return
        
        # Process files
        lproc = 0
        for file in file_list:
            
            try: 
                
                # Process the file:
                new_lproc = ProcessJsonListingFile(file)
                
                if new_lproc is not None and new_lproc > lproc:
                    lproc = new_lproc

            except Exception as exc:
            
                errstr = 'Failed to process file: ' + file
                
                if hasattr(args, 'halt') and args.halt:
                    raise Exception(errstr)
                logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))

        # Earlier startup sessions, if the directory's dives were read
        if file_list:
            for file in session_list:
                new_lproc = ProcessJsonListingFile(file, startup_session=True)
                if new_lproc is not None and new_lproc > lproc:
                    lproc = new_lproc
            
        # Queue the lastprocessed file; it is written once the aggregate and plot files have been
        # written, so a failed or interrupted run is retried on the next run.
        if lproc > 0:
            lastprocessed_pending.append((fpath_lproc, lproc))
        
    except Exception as exc:
        
        # raise Exception('Failed to process directory: '  + dpath)
        
        errstr = 'Failed to process directory: '  + dpath
        
        if hasattr(args, 'halt') and args.halt:
            raise Exception(errstr)
        logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
        
    logger.debug('Processed directory: ' + dpath + ' ')

def WriteLastProcessedFiles():
    """Write the .lastprocessed files queued in lastprocessed_pending.

    Each file gets the newest modification time (seconds since the epoch) of the JSON files read
    from its directory. Called after the aggregate and plot files have been written. A failure is
    logged and swallowed unless --halt-on-error (-H) is given.
    """

    for fpath_lproc, lproc in lastprocessed_pending:

        try:
            with open(fpath_lproc, 'w', encoding='utf-8') as file:
                file.write(str(lproc))
        except Exception as exc:

            errstr = 'Failed write lastprocessed file: ' + fpath_lproc

            if hasattr(args, 'halt') and args.halt:
                raise Exception(errstr)
            logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))

def ProcessJsonListingFile(fpath, startup_session=False):
    """Read one per-dive JSON file and add its Dive object to float_map.

    With startup_session, the file is an earlier startup session's (STARTUP_SESSION_JSON): it is
    read whatever the -i regexes say, and its Dive goes to the Float's startup_sessions, not its
    dives (it is used only by StartupSessions).

    Skips the file if it doesn't exist, doesn't match an --include (-i) regex, or has a json_vers
    other than JSON_VERSION. Records the path (with the --strip-path, -S, regex removed) in
    dive.json_file, sets dive.list_file.mtime to the file's modification time, and appends the
    dive to the Float of its WHOI id, creating the Float if needed and updating its DAC and WMO
    ids. A failure is logged and swallowed unless --halt-on-error (-H) is given.

    Args:
        fpath: Path of a JSON file written by xmtps-list2json.py.

    Returns:
        The file's modification time (seconds since the epoch), or None if it was skipped or
        failed.
    """
    
    global float_map
    
    dive_data = Dive()
    
    
    fpath = re.sub('\\\\', '/', fpath)
    
    try: 
        
        # Check file:
        if not os.path.exists(fpath) or not os.path.isfile(fpath):
            logger.error('Invalid path: ' + fpath)
            return None
        
        # Check inclusions:
        if args.include is not None and len(args.include) and not startup_session:
            include = False
            for re_include in args.include:
                if re.search(re_include, fpath):
                    include = True
                    break
            if not include:
                logger.debug('Ignoring file not included by REGEX: ' + fpath + ' ...')
                return None
            
        # TODO Check exclusions:
            
        logger.debug('Processsing file: ' + fpath + ' ...')
        
        # TODO Get file properies
        # dive_data.list_file.path = re.sub('.*/alamo/', '', fpath)
        # dive_data.list_file.mtime.dt_from_epoch(os.path.getmtime(fpath))
        
        # Read file:
            
        try:
            file = open(fpath, 'r', encoding='utf-8')
            dive_json = file.read()
            file.close()
        except:
            raise Exception('Failed to read file:' + fpath)
            
        # Decode file: 
        
        try:     
            dive_data = jsonpickle.decode(dive_json, keys=True) 
        except:
            raise Exception('Failed do decode file:' + fpath)
            
        # TODO Check JSON version
        if dive_data.json_vers != JSON_VERSION:
            logger.warning('Ignoring file with mismatched JSON version: ' + fpath)
            return None
            
        # Get JSON file info
        dive_data.json_file = File()
        dive_data.json_file.path = fpath
        
        if hasattr(args, 'strip') and len(args.strip):
            dive_data.json_file.path = re.sub(args.strip, '', dive_data.json_file.path)
        
        
        dive_data.list_file.mtime.dt_from_epoch(os.path.getmtime(fpath))
        
        # Save dive data
        
        if not dive_data.id.whoi in float_map:
            float_map[dive_data.id.whoi] = Float(dive_data.id)
        if startup_session:
            if not hasattr(float_map[dive_data.id.whoi], 'startup_sessions'):
                float_map[dive_data.id.whoi].startup_sessions = []
            float_map[dive_data.id.whoi].startup_sessions.append(dive_data)
            return os.path.getmtime(fpath)
        float_map[dive_data.id.whoi].dives.append(dive_data)
        float_map[dive_data.id.whoi].id.dac = dive_data.id.dac
        float_map[dive_data.id.whoi].id.wmo = dive_data.id.wmo
        
        return os.path.getmtime(fpath)
        
    except Exception as exc:
            
        errstr = 'Failed to proces file: ' + fpath
        
        if hasattr(args, 'halt') and args.halt:
            raise Exception(errstr)
        logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
        
    return None 
        
def WriteAggregateJsonFiles():
    """Write the aggregate JSON files of each float in float_aggregate_map.

    Writes each DataFrame of the float's aggregate data that is present to
    <output>/<id>/<id>_<key>.json (--output, -o; the float directory is created if needed) in
    pandas 'split' orientation without the index: ascent, descent, drift, engineering, mission,
    engineering_data, engineering_errors, gps, profile, profile_position, pump, sbd, surface, wave,
    wave_spectra, iridium_position, displacement_submerged, displacement_surface and
    cycle_timing. The summary dict is written jsonpickle-encoded to <id>_summary.json; a failure
    to write it is logged and swallowed unless --halt-on-error (-H) is given. Floats without a
    valid 'id' are logged and skipped.

    Raises:
        Exception: If the output directory doesn't exist, or on any other failure.
    """
    
    global float_aggregate_map
    
    try:
        
        # Check output directory:
            
        if not hasattr(args, 'output'):
            raise Exception('Output directory not specified.')
        dpath_out = re.sub('\\\\', '/', args.output)
        if not os.path.isdir(dpath_out):
            raise Exception('Output directory not found: ' + dpath_out)
        
        # Iterate over float aggregate data:
        
        for float_id in float_aggregate_map.keys():
            
            logger.info('Writing aggregate files for float {:04d}...'.format(float_id))
            
            float_aggregate_data = float_aggregate_map[float_id]
            
            # Check aggregate data object:
                
            if not 'id' in float_aggregate_data:
                logger.error('Invalid aggregate data object, no \'id\'.')
                continue
            if not hasattr(float_aggregate_data['id'], 'whoi'):
                logger.error('Invalid aggregate data object, no \'id.whoi\'.')
                continue
    
            # Generate path:
                
            dpath_float = os.path.join(dpath_out, '{}'.format(float_aggregate_data['id'].whoi))
            dpath_float = re.sub('\\\\', '/', dpath_float)
            
            if not os.path.isdir(dpath_float):
                if os.path.exists(dpath_float): 
                    raise Exception('Invalid path: \'' + dpath_float + '\'')
                else:
                    logger.warning('Creating directory: \'' + dpath_float + '\'')
                    os.makedirs(dpath_float)
                    
            
            # Write aggregate ascent data:
                
            if not 'ascent' in float_aggregate_data:
                logger.warning('No ascent data for float {}'.format(float_id))
            else:
                fpath = os.path.join(dpath_float, '{}_ascent.json'.format(float_id))
                fpath = re.sub('\\\\', '/', fpath)
                
                logger.debug('Writing aggregegate ascent file: ' + fpath)
                float_aggregate_data['ascent'].to_json(fpath, orient='split', index=False)
            
            # Write aggregate ascent data:
                
            if not 'descent' in float_aggregate_data:
                logger.warning('No descent data for float {}'.format(float_id))
            else:
                fpath = os.path.join(dpath_float, '{}_descent.json'.format(float_id))
                fpath = re.sub('\\\\', '/', fpath)
                
                logger.debug('Writing aggregegate descent file: ' + fpath)
                float_aggregate_data['descent'].to_json(fpath, orient='split', index=False)
                
            # Write drift data file:    
                
            if not 'drift' in float_aggregate_data:
                logger.debug('No drift data for float {}'.format(float_id))
            else:
                fpath = os.path.join(dpath_float, '{}_drift.json'.format(float_id))
                fpath = re.sub('\\\\', '/', fpath)
                
                logger.debug('Writing aggregegate drift file: ' + fpath)
                float_aggregate_data['drift'].to_json(fpath, orient='split', index=False)
                
            # Write engineering data file:    
                
            if not 'engineering' in float_aggregate_data:
                logger.warning('No engineering data for float {}'.format(float_id))
            else:
                fpath = os.path.join(dpath_float, '{}_engineering.json'.format(float_id))
                fpath = re.sub('\\\\', '/', fpath)
                
                logger.debug('Writing aggregegate engineering file: ' + fpath)
                float_aggregate_data['engineering'].to_json(fpath, orient='split', index=False)

            # Write mission parameter, engineering value and engineering error files:

            for key in ('mission', 'engineering_data', 'engineering_errors', 'energy', 'microstructure',
                        'microstructure_bands'):
                if key in float_aggregate_data:
                    fpath = os.path.join(dpath_float, '{}_{}.json'.format(float_id, key))
                    fpath = re.sub('\\\\', '/', fpath)

                    logger.debug('Writing aggregegate {} file: '.format(key) + fpath)
                    float_aggregate_data[key].to_json(fpath, orient='split', index=False)

            # Write gps data file:    
                
            if not 'gps' in float_aggregate_data:
                logger.warning('No gps data for float {}'.format(float_id))
            else:
                fpath = os.path.join(dpath_float, '{}_gps.json'.format(float_id))
                fpath = re.sub('\\\\', '/', fpath)
                
                logger.debug('Writing aggregegate gps file: ' + fpath)
                float_aggregate_data['gps'].to_json(fpath, orient='split', index=False)

            # Write aggregate profile file:
            
            if not 'profile' in float_aggregate_data:
                logger.warning('No profile data for float {}'.format(float_id))
            else:
                fpath = os.path.join(dpath_float, '{}_profile.json'.format(float_id))
                fpath = re.sub('\\\\', '/', fpath)
                
                logger.debug('Writing aggregegate profile file: ' + fpath)
                float_aggregate_data['profile'].to_json(fpath, orient='split', index=False)
 
            # Write profile positions file:
            
            if not 'profile_position' in float_aggregate_data:
                logger.warning('No profile data for float {}'.format(float_id))
            else:
                fpath = os.path.join(dpath_float, '{}_profile_position.json'.format(float_id))
                fpath = re.sub('\\\\', '/', fpath)
                
                logger.debug('Writing aggregegate profile position file: ' + fpath)
                float_aggregate_data['profile_position'].to_json(fpath, orient='split', index=False)

            # Write pump file:
            
            if not 'pump' in float_aggregate_data:
                logger.warning('No pump data for float {}'.format(float_id))
            else:
                fpath = os.path.join(dpath_float, '{}_pump.json'.format(float_id))
                fpath = re.sub('\\\\', '/', fpath)
                
                logger.debug('Writing aggregegate pump file: ' + fpath)
                float_aggregate_data['pump'].to_json(fpath, orient='split', index=False)

                
            # Write aggregate SBD file
            
            if not 'sbd' in float_aggregate_data:
                logger.warning('No SBD data for float {}'.format(float_id))
            else:
                fpath = os.path.join(dpath_float, '{}_sbd.json'.format(float_id))
                fpath = re.sub('\\\\', '/', fpath)
                
                logger.debug('Writing aggregegate SBD file: ' + fpath)
                float_aggregate_data['sbd'].to_json(fpath, orient='split', index=False)

            # Write aggregate Iridium sessions without SBD data file

            if 'sbd_session' in float_aggregate_data:
                fpath = os.path.join(dpath_float, '{}_sbd_session.json'.format(float_id))
                fpath = re.sub('\\\\', '/', fpath)

                logger.debug('Writing aggregate Iridium session file: ' + fpath)
                float_aggregate_data['sbd_session'].to_json(fpath, orient='split', index=False)

            # Write aggregate SBD data by message type file

            if 'sbd_type' in float_aggregate_data:
                fpath = os.path.join(dpath_float, '{}_sbd_type.json'.format(float_id))
                fpath = re.sub('\\\\', '/', fpath)

                logger.debug('Writing aggregegate SBD data by message type file: ' + fpath)
                float_aggregate_data['sbd_type'].to_json(fpath, orient='split', index=False)

            # Write aggregate surfa file
            
            if not 'surface' in float_aggregate_data:
                logger.warning('No surface data for float {}'.format(float_id))
            else:
                fpath = os.path.join(dpath_float, '{}_surface.json'.format(float_id))
                fpath = re.sub('\\\\', '/', fpath)
                
                logger.debug('Writing aggregegate surface file: ' + fpath)
                float_aggregate_data['surface'].to_json(fpath, orient='split', index=False)
                
            # Write wave file
            
            if not 'wave' in float_aggregate_data:
                logger.debug('No wave data for float {}'.format(float_id))
            else:
                fpath = os.path.join(dpath_float, '{}_wave.json'.format(float_id))
                fpath = re.sub('\\\\', '/', fpath)
                
                logger.debug('Writing aggregegate wave file: ' + fpath)
                float_aggregate_data['wave'].to_json(fpath, orient='split', index=False)

            # Write wave spectra file
            
            if not 'wave_spectra' in float_aggregate_data:
                logger.debug('No wave spectra data for float {}'.format(float_id))
            else:
                fpath = os.path.join(dpath_float, '{}_wave_spectra.json'.format(float_id))
                fpath = re.sub('\\\\', '/', fpath)
                
                logger.debug('Writing aggregegate wave spectra file: ' + fpath)
                float_aggregate_data['wave_spectra'].to_json(fpath, orient='split', index=False)
    
            # Write aggregate Iridium positions file
            
            if not 'iridium_position' in float_aggregate_data:
                logger.warning('No iridium position data for float {}'.format(float_id))
            else:
                fpath = os.path.join(dpath_float, '{}_iridium_position.json'.format(float_id))
                fpath = re.sub('\\\\', '/', fpath)
                
                logger.debug('Writing aggregegate iridium positions file: ' + fpath)
                float_aggregate_data['iridium_position'].to_json(fpath, orient='split', index=False)
 
            # Write submerged displacement file
            
            if not 'displacement_submerged' in float_aggregate_data:
                logger.warning('No submerged displacement data for float {}'.format(float_id))
            else:
                fpath = os.path.join(dpath_float, '{}_displacement_submerged.json'.format(float_id))
                fpath = re.sub('\\\\', '/', fpath)
                
                logger.debug('Writing submerged displacement file: ' + fpath)
                float_aggregate_data['displacement_submerged'].to_json(fpath, orient='split', index=False)
 
            # Write surface displacement file
            
            if not 'displacement_surface' in float_aggregate_data:
                logger.warning('No surface displacement data for float {}'.format(float_id))
            else:
                fpath = os.path.join(dpath_float, '{}_displacement_surface.json'.format(float_id))
                fpath = re.sub('\\\\', '/', fpath)
                
                logger.debug('Writing surface displacement file: ' + fpath)
                float_aggregate_data['displacement_surface'].to_json(fpath, orient='split', index=False)
 
            # Write cycle timing file
            
            if not 'cycle_timing' in float_aggregate_data:
                logger.warning('No cycle timing data for float {}'.format(float_id))
            else:
                fpath = os.path.join(dpath_float, '{}_cycle_timing.json'.format(float_id))
                fpath = re.sub('\\\\', '/', fpath)
                
                logger.debug('Writing cycle timing file: ' + fpath)
                float_aggregate_data['cycle_timing'].to_json(fpath, orient='split', index=False)
                
            # Write summary file
            
            if not 'summary' in float_aggregate_data:
                logger.warning('No cycle summary data for float {}'.format(float_id))
            else:
                try: 
                
                    fpath = os.path.join(dpath_float, '{}_summary.json'.format(float_id))
                    fpath = re.sub('\\\\', '/', fpath)
                    
                    with open(fpath, 'w', encoding='utf-8') as file:
                        dive_json = jsonpickle.encode(float_aggregate_data['summary'], unpicklable=True, keys=True, indent=2,  separators=(',', ':'))
                        # dive_json = jsonpickle.encode(dive_data, unpicklable=True, separators=(',', ':'))
                        file.write(dive_json)
                        
                    
                except Exception as exc:
                   
                    errstr = 'Failed to write summary file: ' + fpath
                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
 
    except:
        raise Exception('Failed to write aggregate JSON files.')
 
def HasAggregateData(float_aggregate_data, key):
    """True if the float's aggregate data has a non-empty table key."""
    return key in float_aggregate_data and float_aggregate_data[key] is not None and len(float_aggregate_data[key]) > 0


def PageFigure(figs_meta_dict, section, id):
    """The figure metadata of plot id in a float page section (FLOAT_PAGE_SECTIONS), or of its
    fallback plot when it was not written; None if neither exists."""
    if id in figs_meta_dict:
        return figs_meta_dict[id]
    alt = section.get('fallback', {}).get(id)
    return figs_meta_dict.get(alt) if alt else None


def WriteHtmlFile(float_id, runtime_s=None):
    """Write the index.html page of one float's plots to <plots>/<id>/index.html.

    The page has a fixed navigation pane, the sections of FLOAT_PAGE_SECTIONS (small plot images,
    each linking to its interactive HTML plot: positions and trajectory, profile, wave, descent,
    drift, ascent and surface data, then the engineering data by subsystem), and a "Figure Files" table listing every
    figure with its thumbnail, category and the sizes of its HTML and PNG files. It is built from
    the figure metadata that WritePlotFiles stores in float_aggregate_map[float_id]['figures']. A
    failure is logged and swallowed unless --halt-on-error (-H) is given.

    The footer (PageStatus.WriteStatusFooter, without the decoder status) gives the update time,
    the time since (filled in by the browser) and runtime_s, the Python utility version and the
    XMTPS version.

    Args:
        float_id: WHOI id of the float (a key of float_aggregate_map).
        runtime_s: seconds spent writing this float's plots, or None to leave the runtime out.
    """

    global float_aggregate_map

    try:
    
        # Generate path
    
        if not hasattr(args, 'plot_output'):
            raise Exception('Plot output directory not specified.')
        dpath_float = re.sub('\\\\', '/', os.path.join(args.plot_output, '{}'.format(float_id)))
        fpath_html = re.sub('\\\\', '/', os.path.join(dpath_float, 'index.html'))
    
        # Check aggregate data object
        
        if not float_id in float_aggregate_map.keys():
            raise Exception('Aggregate data for float {} not found.'.format(float_id))
        float_aggregate_data = float_aggregate_map[float_id]
        if not 'figures' in float_aggregate_data.keys():
            raise Exception('Figure metadata data for float {} not found.'.format(float_id))
        figs_meta_dict = float_aggregate_data['figures']

        # The sections shown for this float (FLOAT_PAGE_SECTIONS): those shown only with data or
        # with a plot are left out, with their navigation links, when there is none; a
        # heading-only section ('sub') when none of the subsections after it is shown.
        page_sections = []
        for section in FLOAT_PAGE_SECTIONS:
            if section['show'] == 'always' or section['show'] == 'sub' \
                    or (section['show'] == 'data' and HasAggregateData(float_aggregate_data, section['data'])) \
                    or (section['show'] == 'figs' and any(PageFigure(figs_meta_dict, section, id) for row in section['rows'] for id in row)):
                page_sections.append(section)
        page_sections = [ x for k, x in enumerate(page_sections)
                          if x['show'] != 'sub' or (k + 1 < len(page_sections) and page_sections[k + 1]['level'] > x['level']) ]

    
        # Create document
        
        doc, tag, text = Doc().tagtext()
        
        doc.asis('<!DOCTYPE html>')
        with tag('html'):
        
            # Create head
            
            with tag('head'):

                # the web server sends no charset, so without this browsers read the UTF-8 page as
                # Windows-1252 and show an en dash as 'â€“'
                doc.stag('meta', charset='utf-8')

                with tag('title'):
                    text('{}'.format(float_id))
                    
                # Create styles
                    
                with(tag('style')):
                
                    # Create styles - general
                
                    text('a { color: #2196F3; text-decoration: none; } ')
                    text('a:hover {color: #064579;} ')
                    text('body { font-family: "Open Sans", verdana, arial, sans-serif; margin: 5px; } ')
                    
                    # Create styles - headings
                    
                    text('h2 { font-size: 24px; } ')
                    text('h3 { font-size: 19px; color: #444; } ')
                    
                    # Create styles - tables
                    
                    text('th { text-align: left; } ')
                    
                    # Create styles - navigation links
                    
                    text('.nav { width: 125px; position: fixed; z-index: 1; top: 10px; left: 10px; overflow-x: hidden; background: #f9f9f9; padding: 2px 0 6px 0; line-height: 1.4; border: 1px solid #dcdcdc; border-radius: 5px; } ')
                    text('.nav a { font-size: 12px; padding: 5px 8px; } ')
                    text('.nav a.sub { padding-left: 16px; font-size: 11px; white-space: nowrap; } ')

                    # Create styles - plot divs

                    text('.plots-top-div { margin-left: 130px; width: 85%; } ')
                    text('.plots-div {{ margin: auto; max-width: {}px; }} '.format(opts['figWide']['small_width']+25))
                    
                    # Create styles - figures
                    
                    
                    text('.fig, .fig2 { max-width: 50%; padding-top: 10px; margin: auto; } ')
                    text('.figWide, .figWideL, .figWideXL, .figWideXXL, .figWideS, .figWideXS { max-width: 100%; padding-top: 10px; margin: auto; } ')
                    
                    # Create styles - figures table
                    
                    text('.figt { font-size: 11px; margin: auto; } ')
                    text('.figt tbody td { height: 110px; padding: 5px; vertical-align: top; max-width: 220px; } ')
                    text('.figt tbody td img {{ width: {}px; text-align: center; }} '.format(opts['figThumb']['width']))
                    
                    # Create styles - footer
                    
                    text('.footer { font-size: 12px; color: #aaa; padding: 40px; display: flex; justify-content: space-between; align-items: flex-end; } ')

            # Create body

            with tag('body'):
            
                # Create navigation pane
            
                with tag('div', klass="nav"):
                    
                    with tag('a', href='#top'):
                        doc.asis('&#8679 Top')
                    doc.stag('br')
                    for section in page_sections:
                        if section['title'] is not None:
                            with tag('a', href='#' + section['anchor'], **({'klass': 'sub'} if section['level'] > 2 else {})):
                                text(section['title'])
                            doc.stag('br')
                    with tag('a', href='#figs'):
                        text('Figure Files')
                    doc.stag('br')
                    with tag('a', href='/alamo/'):
                        doc.asis('&#8678 Back')
                    
            
                # Create main plots div
            
                with tag('div', id='top', klass="plots-top-div"):
                    with tag('div', klass="plots-div"):
                    
                        # Plot sections, as in FLOAT_PAGE_SECTIONS
                        
                        for section in page_sections:
                        
                            if section['title'] is not None:
                                with tag('h{}'.format(section['level']), id=section['anchor']):
                                    text(section['title'])
                        
                            if section['data'] is not None and not HasAggregateData(float_aggregate_data, section['data']) \
                                    and not any(PageFigure(figs_meta_dict, section, id) for row in section['rows'] for id in row):
                                with tag('p'):
                                    text('No {} data.'.format(section['title'].lower().replace(' data', '')))
                                doc.stag('br')
                                continue
                        
                            for row in section['rows']:
                                count = 0
                                for id in row:
                                    fig_meta = PageFigure(figs_meta_dict, section, id)
                                    if fig_meta is None:
                                        continue
                                    with tag('a', href=fig_meta['fpath_html']):
                                        doc.stag(
                                            'img',
                                            alt=fig_meta['title'],
                                            klass=fig_meta['size'],
                                            title=fig_meta['title'],
                                            src=fig_meta['fpath_img_small'])
                                    count = count + 1
                                if count > 0:
                                    doc.stag('br')
                        
                        # TODO Generate table of data files
                        

                        #  Generate table of all plots
                        
                        with tag('h2', id='figs'):
                            text('Figure Files')
                        
                        with tag('table', klass='figt'):
                        
                            with tag('thead'):
                                with tag('tr'):
                                    with tag('th'):
                                        text(' ')
                                    with tag('th'):
                                        text('Title')
                                    with tag('th'):
                                        text('Category')
                                    with tag('th'):
                                        text(' ')
                                    with tag('th'):
                                        text('Files')
                                
                            with tag('tbody'):
                                i=0
                                for key in sorted(figs_meta_dict.keys()):
                                    fig_meta = figs_meta_dict[key]
                                    i=i+1
                                    
                                    with tag('tr'):
                                    
                                        with tag('td'): # no.
                                            text('{}'.format(i))
                                        
                                        with tag('td'): # title
                                            # text(re.sub('.*: ', '',fig_meta['title']))
                                            doc.asis(fig_meta['title'])
                                        
                                        with tag('td'): # category
                                            text(fig_meta['category'])
                                            
                                        
                                        with tag('td'): # image
                                            with tag('div'):
                                                with tag('a', href=fig_meta['fpath_html']):
                                                    doc.stag(
                                                        'img', 
                                                        alt=fig_meta['title'],
                                                        klass='itiny', 
                                                        src=fig_meta['fpath_img_thumb'])
                                        
                                        with tag('td'): # files
                                            text(key)
                                            
                                            doc.stag('br')
                                            # with tag('a', href=fig_meta['fpath_json']):
                                                # text('.json')
                                            # text(' ({:.1f}kB)'.format(fig_meta['size_json']/1024.))
                                            # doc.stag('br')
                                            with tag('a', href=fig_meta['fpath_html']):
                                                text('.html')
                                            text(' ({:.1f}kB)'.format(fig_meta['size_html']/1024.))
                                            doc.stag('br')                                       
                                            
                                            with tag('a', href=fig_meta['fpath_img_small']):
                                                text('.png [{}x{}]'.format(opts[fig_meta['size']]['small_width'], opts[fig_meta['size']]['small_height']))
                                            text(' ({:.1f}kB)'.format(fig_meta['size_img_small']/1024.))
                                            doc.stag('br')
                                            
                                            with tag('a', href=fig_meta['fpath_img']):
                                                text('.png [{}x{}]'.format(opts[fig_meta['size']]['width'], opts[fig_meta['size']]['height']))
                                            text(' ({:.1f}kB)'.format(fig_meta['size_img']/1024.))
                                            doc.stag('br')
                                            
                                            # with tag('a', href=fig_meta['fpath_svg_small']):
                                            #     text('.svg [{}x{}]'.format(opts[fig_meta['size']]['small_width'], opts[fig_meta['size']]['small_height']))
                                            # text(' ({:.1f}kB)'.format(fig_meta['size_svg_small']/1024.))
                                            # doc.stag('br')
                                            
                                            # with tag('a', href=fig_meta['fpath_svg']):
                                            #     text('.svg [{}x{}]'.format(opts[fig_meta['size']]['width'], opts[fig_meta['size']]['height']))
                                            # text(' ({:.1f}kB)'.format(fig_meta['size_svg']/1024.))
                                        
 
                # Create footer
                
                # Update time (with the time since, filled in by the browser) and this float's
                # plot run time, the Python utility version and the decoder version
                with tag('div', klass='footer'):
                    with tag('i'):
                        WriteStatusFooter(doc, tag, text, JSON_VERSION, runtime_s, decoder_status=False)
                    WriteFooterImage(doc, tag, '../img', margin_bottom_px=0)
                        
        
        
        
        
        # write file
        
        with open(fpath_html, 'w', encoding='utf-8') as fout:
            # fout.write(indent(
            #     doc.getvalue(),
            #     indentation = '  ',
            #     newline = '\n',
            #     indent_text = True
            #     ))
            fout.write(doc.getvalue())
    
    except Exception as exc:
        errstr = 'Failed to write HTML file: ' + fpath_html
        if hasattr(args, 'halt') and args.halt:
            raise Exception(errstr)
        logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))

def ContourLines(x, y, z, level):
    """Return the lines where z crosses level, as a list of (xs, ys) arrays (marching squares).

    x, y: increasing cell-center coordinates; z: shape (len(y), len(x)), NaN cells are skipped.
    The crossing on each cell edge is interpolated linearly. Segments are joined into lines at
    shared edge points; saddle cells are split so the corner at the high values' diagonal is cut
    off. Replaces Plotly's contour trace, which would store the whole grid once per contour trace.
    """
    from collections import deque

    hi = z > level
    a, b, c, d = z[:-1, :-1], z[:-1, 1:], z[1:, 1:], z[1:, :-1]   # SW, SE, NE, NW corners
    case = (hi[:-1, :-1] * 1 + hi[:-1, 1:] * 2 + hi[1:, 1:] * 4 + hi[1:, :-1] * 8)
    case[np.isnan(a) | np.isnan(b) | np.isnan(c) | np.isnan(d)] = 0
    X0, Y0 = np.meshgrid(x[:-1], y[:-1])
    X1, Y1 = np.meshgrid(x[1:], y[1:])

    def edge(name, m):
        """Crossing points on one edge of the cells selected by mask m."""
        with np.errstate(divide = 'ignore', invalid = 'ignore'):
            if name == 'S':
                t = (level - a[m]) / (b[m] - a[m])
                return X0[m] + t * (X1[m] - X0[m]), Y0[m]
            if name == 'N':
                t = (level - d[m]) / (c[m] - d[m])
                return X0[m] + t * (X1[m] - X0[m]), Y1[m]
            if name == 'W':
                t = (level - a[m]) / (d[m] - a[m])
                return X0[m], Y0[m] + t * (Y1[m] - Y0[m])
            t = (level - b[m]) / (c[m] - b[m])
            return X1[m], Y0[m] + t * (Y1[m] - Y0[m])

    # Edge pairs crossed, per case (a case and its complement cross the same edges)
    table = {1: [('W', 'S')], 2: [('S', 'E')], 3: [('W', 'E')], 4: [('E', 'N')],
             5: [('S', 'E'), ('W', 'N')], 6: [('S', 'N')], 7: [('W', 'N')], 8: [('W', 'N')],
             9: [('S', 'N')], 10: [('W', 'S'), ('E', 'N')], 11: [('E', 'N')], 12: [('W', 'E')],
             13: [('S', 'E')], 14: [('W', 'S')]}
    segs = []
    for k, pairs in table.items():
        m = case == k
        if not m.any():
            continue
        for e1, e2 in pairs:
            xa, ya = edge(e1, m)
            xb, yb = edge(e2, m)
            segs += list(zip(zip(xa.tolist(), ya.tolist()), zip(xb.tolist(), yb.tolist())))

    # Join segments into lines: shared edge points are computed from the same two grid values,
    # so they match exactly
    ends = {}
    for k, (p, q) in enumerate(segs):
        ends.setdefault(p, []).append(k)
        ends.setdefault(q, []).append(k)
    used = np.zeros(len(segs), dtype = bool)
    lines = []
    for k in range(len(segs)):
        if used[k]:
            continue
        used[k] = True
        line = deque((segs[k][0], segs[k][1]))
        for forward in (True, False):
            while True:
                tip = line[-1] if forward else line[0]
                nxt = next((j for j in ends.get(tip, []) if not used[j]), None)
                if nxt is None:
                    break
                used[nxt] = True
                p, q = segs[nxt]
                other = q if p == tip else p
                if forward:
                    line.append(other)
                else:
                    line.appendleft(other)
        pts = np.array(line)
        lines.append((pts[:, 0], pts[:, 1]))
    return lines

def PositionBathymetryFigure(float_id, df_profiles, dives, colors):
    """Return the 'position' figure: profile positions over bathymetry, or None without bathymetry.

    Plain lon/lat axes (Plotly's geo and tile maps can't hover a raster), with the latitude axis
    scaled by 1/cos(mid-latitude) so shapes are true near the float, over a region square in km:
    the profiles plus a 0.6 degree margin. Layers, bottom up: the bathymetry grid (BathymetryGrid)
    as a depth heatmap in whole meters, blue at sea and gray on land (0 m), whose hover gives the
    depth at any point ("12m"; "0m" on land); a hillshade (sun from the northwest, 3x vertical
    exaggeration) as a translucent gray heatmap; isobaths every 500 m (1000 m when deeper than
    6000 m) and the coastline as unlabeled lines (ContourLines);
    the track; one marker per profile in its dive color (colors, indexed as dives), the last
    profile a star, whose hover gives dive, time, position, fix source and the grid depth there.

    Args:
        float_id: WHOI id of the float, for the title.
        df_profiles: the 'profile_position' DataFrame.
        dives: the float's dives, the order of colors.
        colors: one 'rgb(...)' color per dive.
    """
    pos = df_profiles[df_profiles['lat'].notna() & df_profiles['lon'].notna()].sort_values('dt_epoch')
    if len(pos) < 1:
        return None

    # Region: square in km, centered on the profiles. Longitudes are unwrapped around the first
    # profile, so a track across the dateline stays together.
    lon_p = pos['lon'].values.astype(np.double)
    lon_p = lon_p[0] + np.mod(lon_p - lon_p[0] + 180, 360) - 180
    lat_p = pos['lat'].values.astype(np.double)
    clat, clon = (lat_p.min() + lat_p.max()) / 2, (lon_p.min() + lon_p.max()) / 2
    coslat = max(np.cos(np.radians(clat)), 0.1)
    half = max(lat_p.max() - lat_p.min(), (lon_p.max() - lon_p.min()) * coslat) / 2 + 0.6
    region = (clon - half / coslat, clon + half / coslat, max(clat - half, -90), min(clat + half, 90))

    # Very large regions read coarsened, at most about 600 cells a side
    grid = BathymetryGrid(*region, max_cells = 600)
    if grid is None:
        return None
    lon, lat, z = grid
    depth = -z

    # Depth in whole meters (int16, sent as a compact binary array): 0 on land, at least 1 m at
    # sea, so land is a single value that the color scale paints gray and the hover reads "0m"
    depth_m = np.where(depth > 0, np.maximum(np.round(depth), 1), 0).astype(np.int16)

    # Depth colors: gray for land (0 m), light to dark blue from 1 m to the deepest point. The
    # heatmap is drawn as negative depth so that the colorbar has the shallowest depth (and land) at
    # the top; its tick labels and the hover show positive depths.
    dmax = max(float(depth_m.max()), 2.0)
    f1 = 1.0 / dmax
    colorscale = DEPTH_BLUES[:-1] + [[1.0 - f1, DEPTH_BLUES[-1][1]],
                                     [1.0 - f1 * 0.5, 'rgb(190,190,190)'], [1.0, 'rgb(190,190,190)']]
    # Ticks from 0 at a round step (1, 2, 2.5 or 5 times a power of ten, in whole meters) that
    # gives at most 6 intervals over the full depth range: 100 m to 500 m, 1000 m to 5000 m
    steps = [ int(m * 10 ** k) for k in range(6) for m in (1, 2, 2.5, 5) if (m * 10 ** k) % 1 == 0 ]
    step = next((s for s in steps if dmax / s <= 6), steps[-1])
    depth_ticks = list(range(0, int(dmax) + 1, step))

    # Hillshade: cosine of the angle between the surface normal and a sun at azimuth 315 degrees,
    # altitude 45 degrees (rows are latitudes, increasing north)
    vexag = 3.0
    dzdy, dzdx = np.gradient(z * vexag, (lat[1] - lat[0]) * 111320, (lon[1] - lon[0]) * 111320 * coslat)
    az, alt = np.radians(315), np.radians(45)
    shade = (-dzdx * np.cos(alt) * np.sin(az) - dzdy * np.cos(alt) * np.cos(az) + np.sin(alt)) \
        / np.sqrt(dzdx ** 2 + dzdy ** 2 + 1)
    shade = np.round(np.clip(shade, 0, 1) * 255).astype(np.uint8)

    name = bathymetry['name'] if bathymetry else 'bathymetry'
    fig = go.Figure()
    fig.add_trace(go.Heatmap(
        x=np.round(lon, 5), y=np.round(lat, 5), z=-depth_m, zmin=-dmax, zmax=0, colorscale=colorscale,
        customdata=depth_m, hovertemplate='depth = %{customdata} m<extra></extra>',
        colorbar=dict(title=dict(text='Depth [m]'), len=0.6, y=0.3,
                      tickvals=[-d for d in depth_ticks], ticktext=[str(d) for d in depth_ticks]),
        name='depth'))
    fig.add_trace(go.Heatmap(
        x=np.round(lon, 5), y=np.round(lat, 5), z=shade, zmin=0, zmax=255, opacity=0.35,
        hoverinfo='skip', showscale=False,
        colorscale=[[0, 'rgb(0,0,0)'], [1, 'rgb(255,255,255)']], name='hillshade'))

    # Isobaths every 500 m (1000 m when deeper than 6000 m) and the coastline, computed once as
    # lines (ContourLines), unlabeled
    def polyline(lines):
        xs, ys = [], []
        for lx, ly in lines:
            xs += np.round(lx, 4).tolist() + [None]
            ys += np.round(ly, 4).tolist() + [None]
        return xs, ys

    if dmax >= 500:
        iso = 500 if dmax <= 6000 else 1000
        iso_x, iso_y = [], []
        for level in np.arange(iso, np.floor(dmax / iso) * iso + 1, iso):
            lx, ly = polyline([l for l in ContourLines(lon, lat, depth, level) if len(l[0]) > 3])
            iso_x += lx
            iso_y += ly
        fig.add_trace(go.Scatter(x=iso_x, y=iso_y, mode='lines', hoverinfo='skip', name='isobaths',
                                 line=dict(color='rgba(40,40,40,0.55)', width=0.7)))
    if (depth_m == 0).any():
        cx, cy = polyline(ContourLines(lon, lat, depth, 0))
        fig.add_trace(go.Scatter(x=cx, y=cy, mode='lines', hoverinfo='skip', name='coast',
                                 line=dict(color='rgb(60,60,60)', width=1)))

    # Profiles
    color_of = {d: colors[k] for k, d in enumerate(dives) if k < len(colors)}
    iy = np.abs(lat[:, None] - lat_p[None, :]).argmin(axis=0)
    ix = np.abs(lon[:, None] - lon_p[None, :]).argmin(axis=0)
    pos = pos.assign(lon_u=lon_p, depth=depth_m[iy, ix],
                     color=[color_of.get(d, 'rgb(128,128,128)') for d in pos['dive']])
    fig.add_trace(go.Scatter(x=pos['lon_u'], y=pos['lat'], mode='lines', hoverinfo='skip',
                             line=dict(color='black', width=1.3), name='track'))
    last = pos['dt_epoch'].max()
    for is_last in (False, True):
        d = pos[(pos['dt_epoch'] == last) == is_last]
        fig.add_trace(go.Scatter(
            x=d['lon_u'], y=d['lat'], mode='markers', name='last profile' if is_last else 'profiles',
            customdata=np.stack((d['dive'], d['dt_str'], d['src'], d['depth'], d['lon']), -1),
            hovertemplate=('Dive <b>%{customdata[0]}</b><br>%{customdata[1]|%Y-%m-%d %H:%M}Z<br>'
                           '%{y:.4f}°N %{customdata[4]:.4f}°E<br>source = %{customdata[2]}<br>'
                           'depth = %{customdata[3]} m (' + name + ')<extra></extra>'),
            marker=dict(color=d['color'], size=16 if is_last else 9,
                        symbol='star' if is_last else 'circle',
                        line=dict(color='black', width=0.8 if is_last else 0.4),
                        opacity=1.0 if is_last else 0.85)))

    fig.update_layout(
        title=dict(text='{}: Profile Positions and Bathymetry'.format(float_id)),
        xaxis=dict(title='Longitude [°E]', range=[region[0], region[1]], showgrid=False,
                   constrain='domain', ticks='outside'),
        yaxis=dict(title='Latitude [°N]', range=[region[2], region[3]], showgrid=False,
                   scaleanchor='x', scaleratio=1 / coslat, constrain='domain', ticks='outside'),
        showlegend=False, hovermode='closest', plot_bgcolor='white',
        hoverlabel=dict(font=dict(family='Consolas, monospace', size=14)),
        margin=dict(l=10, r=10, b=20, t=50, pad=4))
    return fig

def FitLength(values, n, fill=np.nan):
    """values as a list of length n: cut, or padded with fill (a record whose arrays are shorter
    than its sample count, such as a one-sample ascent without times or rate)."""
    v = list(values) if values is not None else []
    return v[:n] + [fill] * (n - len(v)) if len(v) != n else v


def RangePercentile(values, q):
    """np.percentile of the finite values as doubles; NaN for each q when there are none (a float
    without that sensor, such as the early temperature-only ALAMOs without salinity)."""
    v = np.asarray(values, dtype=np.double)
    v = v[np.isfinite(v)]
    if v.size < 1:
        return np.full(len(q), np.nan)
    return np.percentile(v, q).astype(np.double)


def DropFigures(figs, keys, reason, float_id):
    """Remove the figures in keys from figs (dict of figures), logging why."""
    gone = [k for k in keys if k in figs]
    for k in gone:
        del figs[k]
    if gone:
        logger.info('{} for float {}: skipping {}'.format(reason, float_id, ', '.join(gone)))


def WriteGeoPlots(float_id, float_aggregate_data, dpath_float, dives, max_dive):
    """Write the geographic position plots for one float; return their figure metadata.

    Takes the shared plot-group parameters (float_id, float_aggregate_data, dpath_float, dives,
    max_dive) and uses float_id, float_aggregate_data, dpath_float and dives.

    Plots the 'profile_position', 'gps', 'iridium_position' and 'sbd' data as position_globe,
    position, position_all and position_gps (category 'position').

    Returns the list of figure metadata dicts from WritePlotImageFiles, empty if there is no
    'profile_position' data. A failure is logged and swallowed unless --halt-on-error (-H) is given.
    """
    
    figs_meta = []
    
    if not 'profile_position' in float_aggregate_data or len(float_aggregate_data['profile_position']) < 1:
        logger.warning('No position data for float {}'.format(float_id))
    else:
    
        try: 


            # Create color range
            
            colors = [colorsys.hsv_to_rgb(x*.666/((len(dives)-1) or 1),.8,1) for x in range(len(dives))][::-1]
            colors = ['rgb'+str(tuple([round(255*y/5)*5 for y in x])) for x in colors]
            
            # Preprocess data
            
            df_profiles = float_aggregate_data['profile_position']
            df_profiles = df_profiles[df_profiles['dive'] >= 0]   # dive 0 (diagnostic) included
            df_profiles = df_profiles[(~df_profiles['lat'].isna()) & (~df_profiles['lon'].isna())]
            
            # 
            
            df_gps = ValidGps(float_aggregate_data['gps'])
            df_gps_pre = df_gps[df_gps['dive'] < 0]
            resets = set(r['dive'] for r in float_aggregate_data['summary'].get('field_resets', []))
            df_iridium = float_aggregate_data['iridium_position']
            df_sbd = float_aggregate_data['sbd']
                                    
            if len(df_profiles) < 1:
                logger.warning('No profile positions after deployment for float {}'.format(float_id))
                return figs_meta
            
            # Calculate map ranges
            
            # TODO handle dateline crossing
            
            rng = dict(
                lat = np.percentile(df_profiles['lat'].values, [0,100]).astype(np.double),
                lon = np.percentile(df_profiles['lon'].values, [0,100]).astype(np.double)
                )
            
            # Check ranges 
            
            position_span = (rng['lat'][1] - rng['lat'][0], rng['lon'][1] - rng['lon'][0])
            position_mid = ((rng['lat'][1] + rng['lat'][0])/2, (rng['lon'][1] + rng['lon'][0])/2)
            position_mean = np.round(
                np.angle(
                    np.sum(np.exp(1j * np.array(df_profiles[['lat','lon']].values).astype(np.double) * np.pi/180.0),0) / len(df_profiles),
                    deg=True
                    ),
                0)
            if position_mean[0] > 27 and position_mean[0] < 29:
                position_mean[0] = 28.5
            
            # position_mean = np.array([
                # np.angle(1.0 / len(df_profiles) * np.sum(np.exp(1j * df_profiles['lat'].values * np.pi/180.0)), deg=True),
                # np.angle(1.0 / len(df_profiles) * np.sum(np.exp(1j * df_profiles['lon'].values * np.pi/180.0)), deg=True),
                # ])
            # position_mean = np.round(position_mean, 0)
            
            if position_span[1] > 1:
            
                # Check aspect ratio    
            
                position_aratio = position_span[0]/position_span[1]
            
                if position_aratio > 0.85:
                    
                    # Correct too-tall aspect ratio to ~ 3:4
                    
                    rng['lon'] = np.array([ position_mid[1], position_mid[1] ]) \
                        + np.array([ -position_span[0], position_span[0] ]) * 2 / 3
                        
                elif position_aratio < 0.65:
                    
                    # Correct too-wide aspect ratio to ~ 3:4
                    
                    rng['lat'] = np.array([ position_mid[0], position_mid[0] ]) \
                        + np.array([ -position_span[1], position_span[1] ]) * 3 / 8
                         
                rng['lat'] = np.round(rng['lat'] + [-0.5, 0.5], 1)
                rng['lon'] = np.round(rng['lon'] + [-0.5, 0.5], 1)  
                    
            else:
                
                # Set minimum range if span is too small
                
                rng['lat'] = np.round(np.array([ position_mid[0], position_mid[0] ]) + [-3.0, 3.0], 1)
                rng['lon'] = np.round(np.array([ position_mid[1], position_mid[1] ]) + [-4.0, 4.0], 1)

            # Generate figures and add trajectory trace
            
            figs=dict(
                position_globe = go.Figure(
                    go.Scattergeo(
                        lat = df_profiles['lat'],
                        lon = df_profiles['lon'],
                        hoverinfo='none',
                        line=dict(
                            color='rgb(0, 0, 0)',
                            width=1,
                            ),
                        mode = 'lines',
                        name = 'Trajectory',
                        ),
                    layout=dict(
                        title=dict(text='{}: Profile Positions'.format(float_id)),
                        showlegend = False,
                        geo = dict(
                            showland = True,
                            showcountries = False,
                            showocean = False,
                            coastlinewidth = 0.5,
                            coastlinecolor = 'rgb(188, 188, 188)',
                            landcolor = 'rgb(220, 220, 220)',
                            # lakecolor = 'rgb(255, 255, 255)',
                            # oceancolor = 'rgb(255, 255, 255)',
                            fitbounds = False,
                            projection = dict(
                                type = 'orthographic',
                                # type = 'satellite',
                                rotation = dict(
                                    lat = position_mean[0],
                                    lon = position_mean[1],
                                    roll = 0,
                                    ),
                                scale = 1.15,
                                ),
                            lataxis = dict(
                                showgrid = True,
                                gridcolor = 'rgb(123, 123, 123)',
                                gridwidth = 0.5,
                                dtick = 15
                                ),
                            lonaxis = dict(
                                showgrid = True,
                                gridcolor = 'rgb(123, 123, 123)',
                                gridwidth = 0.5,
                                dtick = 30
                                ),
                            resolution = 50,
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        ),
                    ),
                position = go.Figure(
                    go.Scattergeo(
                        lat = df_profiles['lat'],
                        lon = df_profiles['lon'],
                        hoverinfo='none',
                        line=dict(
                            color='rgb(0, 0, 0)',
                            width=1,
                            ),
                        mode = 'lines',
                        name = 'Trajectory',
                        ),
                    layout=dict(
                        title=dict(text='{}: Profile Positions'.format(float_id)),
                        showlegend = False,
                        geo = dict(
                            showland = True,
                            showcountries = False,
                            showocean = False,
                            coastlinewidth = 0.5,
                            coastlinecolor = 'rgb(188, 188, 188)',
                            landcolor = 'rgb(220, 220, 220)',
                            # lakecolor = 'rgb(255, 255, 255)',
                            # oceancolor = 'rgb(255, 255, 255)',
                            projection = dict(
                                type = 'winkel tripel',
                                # type = 'satellite',
                                # rotation = dict(
                                #     lat = position_mean[0],
                                #     lon = position_mean[1],
                                #     roll = 0,
                                #     ),
                                # scale = 1,
                                ),
                            fitbounds = False,
                            lataxis = dict(
                                showgrid = True,
                                dtick = 2.5,
                                gridcolor = 'rgb(123, 123, 123)',
                                gridwidth = 0.5,
                                range = rng['lat'],
                                ),
                            lonaxis = dict(
                                showgrid = True,
                                dtick = 5,
                                gridcolor = 'rgb(123, 123, 123)',
                                gridwidth = 0.5,
                                range = rng['lon'],
                                ),
                            resolution = 50,
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        ),
                    ),
                position_all = go.Figure(
                    go.Scattergeo(
                        lat = df_gps['lat'],
                        lon = df_gps['lon'],
                        mode = 'lines',
                        hoverinfo='none',
                        line=dict(
                            color='rgb(0, 0, 0)',
                            width=1,
                            ),
                        showlegend = False,
                        ),
                    layout=dict(
                        title=dict(text='{}: All Positions'.format(float_id)),
                        showlegend = True,
                        geo = dict(
                            showland = True,
                            showcountries = False,
                            showocean = False,
                            coastlinewidth = 0.5,
                            coastlinecolor = 'rgb(188, 188, 188)',
                            landcolor = 'rgb(220, 220, 220)',
                            projection = dict(
                                type = 'winkel tripel',
                                ),
                            fitbounds = False,
                            lataxis = dict(
                                showgrid = True,
                                dtick = 2.5,
                                gridcolor = 'rgb(123, 123, 123)',
                                gridwidth = 0.5,
                                range = rng['lat'],
                                ),
                            lonaxis = dict(
                                showgrid = True,
                                dtick = 5,
                                gridcolor = 'rgb(123, 123, 123)',
                                gridwidth = 0.5,
                                range = rng['lon'],
                                ),
                            resolution = 50,
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(    
                            font=dict(
                                size=10,
                                ),
                            groupclick="toggleitem",
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        ),
                    ),
                position_gps = go.Figure(
                    go.Scattergeo(
                        lat = df_gps['lat'],
                        lon = df_gps['lon'],
                        mode = 'lines',
                        hoverinfo='none',
                        line=dict(
                            color='rgb(0, 0, 0)',
                            width=1,
                            ),
                        showlegend = False,
                        ),
                    layout=dict(
                        title=dict(text='{}: GPS Positions'.format(float_id)),
                        showlegend = True,
                        geo = dict(
                            showland = True,
                            showcountries = False,
                            showocean = False,
                            coastlinewidth = 0.5,
                            coastlinecolor = 'rgb(188, 188, 188)',
                            landcolor = 'rgb(220, 220, 220)',
                            projection = dict(
                                type = 'winkel tripel',
                                ),
                            fitbounds = False,
                            lataxis = dict(
                                showgrid = True,
                                dtick = 2.5,
                                gridcolor = 'rgb(123, 123, 123)',
                                gridwidth = 0.5,
                                range = rng['lat'],
                                ),
                            lonaxis = dict(
                                showgrid = True,
                                dtick = 5,
                                gridcolor = 'rgb(123, 123, 123)',
                                gridwidth = 0.5,
                                range = rng['lon'],
                                ),
                            resolution = 50,
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(    
                            font=dict(
                                size=10,
                                ),
                            groupclick="toggleitem",
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        ),
                    ),
                )
            
            # Add map details
            
            figs['position_globe'].add_trace(
                go.Scattergeo(
                    lat = np.hstack((
                        np.full((91), 23.436), 
                        np.nan, 
                        np.full((91), -23.436),
                        np.nan,
                        np.full((91), 66.564), 
                        np.nan, 
                        np.full((91), -66.564),
                        )),
                    lon = np.hstack((
                        np.linspace(-180, 180, 91), 
                        np.nan, 
                        np.linspace(-180, 180, 91),
                        np.nan, 
                        np.linspace(-180, 180, 91),
                        np.nan, 
                        np.linspace(-180, 180, 91),
                        )),
                    mode = 'lines',
                    hoverinfo='none',
                    line=dict(
                        color='rgb(123, 123, 123)',
                        dash='dash',
                        width=0.5,
                        )
                    ),
                )
            figs['position'].add_trace(
                go.Scattergeo(
                    lat = np.hstack((
                        np.full((91), 23.436), 
                        np.nan, 
                        np.full((91), -23.436),
                        np.nan,
                        np.full((91), 66.564), 
                        np.nan, 
                        np.full((91), -66.564),
                        )),
                    lon = np.hstack((
                        np.linspace(-180, 180, 91), 
                        np.nan, 
                        np.linspace(-180, 180, 91),
                        np.nan, 
                        np.linspace(-180, 180, 91),
                        np.nan, 
                        np.linspace(-180, 180, 91),
                        )),
                    mode = 'lines',
                    hoverinfo='none',
                    line=dict(
                        color='rgb(123, 123, 123)',
                        dash='dash',
                        width=0.5,
                        )
                    ),
                )
            figs['position_all'].add_trace(
                go.Scattergeo(
                    lat = np.hstack((
                        np.full((91), 23.436), 
                        np.nan, 
                        np.full((91), -23.436),
                        np.nan,
                        np.full((91), 66.564), 
                        np.nan, 
                        np.full((91), -66.564),
                        )),
                    lon = np.hstack((
                        np.linspace(-180, 180, 91), 
                        np.nan, 
                        np.linspace(-180, 180, 91),
                        np.nan, 
                        np.linspace(-180, 180, 91),
                        np.nan, 
                        np.linspace(-180, 180, 91),
                        )),
                    mode = 'lines',
                    hoverinfo='none',
                    line=dict(
                        color='rgb(123, 123, 123)',
                        dash='dash',
                        width=0.5,
                        ),
                    showlegend = False,
                    ),
                )
            figs['position_gps'].add_trace(
                go.Scattergeo(
                    lat = np.hstack((
                        np.full((91), 23.436), 
                        np.nan, 
                        np.full((91), -23.436),
                        np.nan,
                        np.full((91), 66.564), 
                        np.nan, 
                        np.full((91), -66.564),
                        )),
                    lon = np.hstack((
                        np.linspace(-180, 180, 91), 
                        np.nan, 
                        np.linspace(-180, 180, 91),
                        np.nan, 
                        np.linspace(-180, 180, 91),
                        np.nan, 
                        np.linspace(-180, 180, 91),
                        )),
                    mode = 'lines',
                    hoverinfo='none',
                    line=dict(
                        color='rgb(123, 123, 123)',
                        dash='dash',
                        width=0.5,
                        ),
                    showlegend = False,
                    ),
                )
            figs['position_globe'].add_trace(
                go.Scattergeo(
                    lat = np.hstack((
                        np.full((4), 0), 
                        # np.array([90, 0, -90, 0])
                        # np.full((91), -23.43639),
                        # np.nan,
                        # np.full((91), 66.56361), 
                        # np.nan, 
                        # np.full((91), -66.56361),
                        )),
                    lon = np.hstack((
                        np.array([0, 1, 2, 0]) * 120, 
                        # np.array([0,180,0,0])
                        # np.linspace(-180, 180, 91),
                        # np.nan, 
                        # np.linspace(-180, 180, 91),
                        # np.nan, 
                        # np.linspace(-180, 180, 91),
                        )),
                    mode = 'lines',
                    hoverinfo='none',
                    line=dict(
                        color='rgb(88, 88, 88)',
                        # dash='dash',
                        width=0.6,
                        )
                    ),
                )
            figs['position'].add_trace(
                go.Scattergeo(
                    lat = np.hstack((
                        np.full((4), 0), 
                        # np.array([90, 0, -90, 0])
                        # np.full((91), -23.43639),
                        # np.nan,
                        # np.full((91), 66.56361), 
                        # np.nan, 
                        # np.full((91), -66.56361),
                        )),
                    lon = np.hstack((
                        np.array([0, 1, 2, 0]) * 120, 
                        # np.array([0,180,0,0])
                        # np.linspace(-180, 180, 91),
                        # np.nan, 
                        # np.linspace(-180, 180, 91),
                        # np.nan, 
                        # np.linspace(-180, 180, 91),
                        )),
                    mode = 'lines',
                    hoverinfo='none',
                    line=dict(
                        color='rgb(88, 88, 88)',
                        # dash='dash',
                        width=0.6,
                        )
                    ),
                )
            figs['position_all'].add_trace(
                go.Scattergeo(
                    lat = np.hstack((
                        np.full((4), 0), 
                        # np.array([90, 0, -90, 0])
                        # np.full((91), -23.43639),
                        # np.nan,
                        # np.full((91), 66.56361), 
                        # np.nan, 
                        # np.full((91), -66.56361),
                        )),
                    lon = np.hstack((
                        np.array([0, 1, 2, 0]) * 120, 
                        # np.array([0,180,0,0])
                        # np.linspace(-180, 180, 91),
                        # np.nan, 
                        # np.linspace(-180, 180, 91),
                        # np.nan, 
                        # np.linspace(-180, 180, 91),
                        )),
                    mode = 'lines',
                    hoverinfo='none',
                    line=dict(
                        color='rgb(88, 88, 88)',
                        # dash='dash',
                        width=0.6,
                        ),
                    showlegend = False,
                    ),
                )
                
            figs['position_gps'].add_trace(
                go.Scattergeo(
                    lat = np.hstack((
                        np.full((4), 0), 
                        # np.array([90, 0, -90, 0])
                        # np.full((91), -23.43639),
                        # np.nan,
                        # np.full((91), 66.56361), 
                        # np.nan, 
                        # np.full((91), -66.56361),
                        )),
                    lon = np.hstack((
                        np.array([0, 1, 2, 0]) * 120, 
                        # np.array([0,180,0,0])
                        # np.linspace(-180, 180, 91),
                        # np.nan, 
                        # np.linspace(-180, 180, 91),
                        # np.nan, 
                        # np.linspace(-180, 180, 91),
                        )),
                    mode = 'lines',
                    hoverinfo='none',
                    line=dict(
                        color='rgb(88, 88, 88)',
                        # dash='dash',
                        width=0.6,
                        ),
                    showlegend = False,
                    ),
                )
            
            
            # Add markers to figures -- predeployment
            
            for dive in df_gps_pre['dive'].values:
                idx = df_gps_pre['dive'] == dive
                # a startup from a reset in the field (FieldResetDives) is marked in red
                reset = int(dive) in resets
                label = 'Field reset GPS' if reset else 'Startup GPS'
                star_color = 'rgb(214, 39, 40)' if reset else 'rgb(0, 0, 0)'
                group = 'Field reset' if reset else 'Startup'
                figs['position_gps'].add_trace(go.Scattergeo(
                            lat = df_gps_pre['lat'][idx],
                            lon = df_gps_pre['lon'][idx],
                            # customdata=np.stack(
                                # (   df_gps_pre['dt_str'].values, 
                                    # df_gps_pre['cep_km'].values
                                # ), 
                                # -1),
                            hovertemplate = '<br>'.join([
                                'Dive <b>{}</b>'.format(dive),
                                label,
                                HoverTime(df_gps_pre[idx]['dt_str'].values[0], seconds = False),
                                '%{lat:.4f}°N %{lon:.4f}°E',
                                'CEP = {:.3f} km'.format(df_gps_pre[idx]['cep_km'].values[0]),
                                '<extra></extra>'
                                ]),
                            # hoverinfo = None,
                            legendgroup='Startup {}'.format(dive),
                            legendgrouptitle=dict(
                                text='{} {}'.format(group, dive),
                                ),
                            opacity = 0.7,
                            marker = dict(
                                color=star_color,
                                line=dict(
                                    color='rgb(0, 0, 0)',
                                    width = 0.5,
                                    ),
                                size=9, 
                                symbol='star',
                                ),
                            mode = 'markers',
                            name = label,
                            ))
                figs['position_all'].add_trace(go.Scattergeo(
                            lat = df_gps_pre['lat'][idx],
                            lon = df_gps_pre['lon'][idx],
                            # customdata=np.stack(
                                # (   df_gps_pre['dt_str'].values, 
                                    # df_gps_pre['cep_km'].values
                                # ), 
                                # -1),
                            hovertemplate = '<br>'.join([
                                'Dive <b>{}</b>'.format(dive),
                                label,
                                HoverTime(df_gps_pre[idx]['dt_str'].values[0], seconds = False),
                                '%{lat:.4f}°N %{lon:.4f}°E',
                                'CEP = {:.3f} km'.format(df_gps_pre[idx]['cep_km'].values[0]),
                                '<extra></extra>'
                                ]),
                            # hoverinfo = None,
                            legendgroup='{}'.format(dive),
                            legendgrouptitle=dict(
                                text='{} <b>{}</b>'.format(group, dive),
                                ),
                            opacity = 0.7,
                            marker = dict(
                                color=star_color,
                                line=dict(
                                    color='rgb(0, 0, 0)',
                                    width = 0.5,
                                    ),
                                size=9, 
                                symbol='star',
                                ),
                            mode = 'markers',
                            name = label,
                            ))
            
            # Add markers to figures -- all positions legend groups
            
            
            for dive in dives:
            
                try: 
                    if(dive < 0):
                        continue
                    
                    legendgroup=str(dive)
                        
                    figs['position_all'].add_trace(go.Scattergeo(
                        lat = [0],
                        lon = [0],
                        # hovertemplate = hovertemplate,
                        hoverinfo= 'none',
                        legendgroup=legendgroup,
                        legendgrouptitle=dict(text='Dive <b>{}</b>'.format(dive)),
                        showlegend = True,
                        opacity = 1,
                        marker = dict(
                            color='rgba(255,255,255,0)',
                            line=dict(
                                color='rgba(255,255,255,0)',
                                ),
                            ),
                        mode = 'markers',
                        name = '',
                        ))
                        
                except Exception as exc:
                    errstr = 'Failed to add traces to profile position plots for float {}, dive {}'.format(float_id, dive)
                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
            
            # Add markers to figure -- profile positions
            
            i=0
            for dive in dives:
            
                try: 
                    df_dive = df_profiles[df_profiles['dive'] == dive]

                    if len(df_dive) < 1:
                        i = i+1
                        continue
                    
                    dt_str = df_dive['dt_str'].values[0]
                    dt_str = dt_str[0:10] + ' ' + dt_str[11:16] + 'Z'
                    
                    hovertemplate = '<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            dt_str,
                            '%{lat:.4f}°N %{lon:.4f}°E',
                            'CEP = {:.3f} km'.format(df_dive['cep_km'].values[0]),
                            'source = ' + df_dive['src'].values[0],
                            '<extra></extra>'
                            ])
                    
                    
                    figs['position_globe'].add_trace(go.Scattergeo(
                        lat = df_dive['lat'],
                        lon = df_dive['lon'],
                        
                        hovertemplate = hovertemplate,
                        opacity = 0.5,
                        marker = dict(
                            color=colors[i],
                            line=dict(
                                color='rgb(0, 0, 0)',
                                width = 0.2,
                                ),
                            # size=12 if (dive == dives[-1]) else 8, 
                            # symbol='star' if dive == dives[-1]  else 'circle',
                            size=10, 
                            symbol='circle',
                            ),
                        mode = 'markers',
                        ))
                    figs['position'].add_trace(go.Scattergeo(
                        lat = df_dive['lat'],
                        lon = df_dive['lon'],
                        hovertemplate = hovertemplate,
                        opacity = 1.0 if (dive == dives[-1]) else 0.5,
                        marker = dict(
                            color=colors[i],
                            line=dict(
                                color='rgb(0, 0, 0)',
                                width = 0.5 if (dive == dives[-1]) else 0.2,
                                ),
                            size=10, 
                            symbol='star' if dive == dives[-1]  else 'circle',
                            ),
                        mode = 'markers',
                        ))
                        
                    legendgroup=str(dive)
                        
                    figs['position_all'].add_trace(go.Scattergeo(
                        lat = df_dive['lat'],
                        lon = df_dive['lon'],
                        # hovertemplate = hovertemplate,
                        hoverinfo = 'none',
                        legendgroup=legendgroup,
                        legendgrouptitle=dict(text='Dive <b>{}</b>'.format(dive)),
                        opacity = 1,
                        marker = dict(
                            color='rgba(255,255,255,0)',
                            line=dict(
                                color='rgb(0, 0, 0)',
                                width = 1,
                                ),
                            size=15, 
                            symbol='star' if dive == dives[-1]  else 'circle',
                            ),
                        mode = 'markers',
                        name='Profile position',
                        ))
                        
                        
                    i=i+1
                    
                except Exception as exc:
                    errstr = 'Failed to add traces to profile position plots for float {}, dive {}'.format(float_id, dive)
                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
            
            

            
            
            # Add markers to figures -- all gps positions and all positions
            
            i=0
            for dive in dives:
            
                try: 
                
                    legendgroup=str(dive)
                
                    idx = (df_gps['dive'] == dive) & (df_gps['idx'] == 1)
                    figs['position_all'].add_trace(go.Scattergeo(
                        lat = df_gps['lat'][idx],
                        lon = df_gps['lon'][idx],
                        hovertemplate = '<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            'GPS before descent',
                            HoverTime(df_gps['dt_str'][idx].values[0], seconds = False),
                            '%{lat:.4f}°N %{lon:.4f}°E',
                            'CEP = {:.3f} km'.format(df_gps['cep_km'][idx].values[0]),
                            '<extra></extra>'
                            ]) if len(df_gps[idx]) > 0 else '',
                        # hoverinfo = None,
                        legendgroup=legendgroup,
                        opacity = 0.7,
                        marker = dict(
                            color=colors[i],
                            line=dict(
                                color='rgb(0, 0, 0)',
                                width = 0.5,
                                ),
                            size=9, 
                            symbol='x',
                            ),
                        mode = 'markers',
                        name = 'GPS before descent',
                        ))
                    idx = (df_gps['dive'] == dive) & (df_gps['idx'] == 3)
                    figs['position_all'].add_trace(go.Scattergeo(
                        lat = df_gps['lat'][idx],
                        lon = df_gps['lon'][idx],
                        customdata = [ HoverTime(x, seconds = False) for x in df_gps['dt_str'][idx].values ],
                        hovertemplate = '<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            'GPS beacon',
                            '%{customdata}',
                            '%{lat:.4f}°N %{lon:.4f}°E',
                            'CEP = {:.3f} km'.format(df_gps['cep_km'][idx].values[0]),
                            '<extra></extra>'
                            ]) if len(df_gps[idx]) > 0 else '',
                        # hoverinfo = None,
                        legendgroup=legendgroup,
                        opacity = 0.7,
                        marker = dict(
                            color=colors[i],
                            line=dict(
                                color='rgb(0, 0, 0)',
                                width = 0.5,
                                ),
                            size=9, 
                            symbol='star',
                            ),
                        mode = 'markers',
                        name = 'GPS beacon',
                        ))
                    idx = (df_gps['dive'] == dive) & ((df_gps['idx'] == 2) | (df_gps['idx'] == 0))
                    figs['position_all'].add_trace(go.Scattergeo(
                        lat = df_gps['lat'][idx],
                        lon = df_gps['lon'][idx],
                        hovertemplate = '<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            'GPS after ascent',
                            HoverTime(df_gps['dt_str'][idx].values[0], seconds = False),
                            '%{lat:.4f}°N %{lon:.4f}°E',
                            'CEP = {:.3f} km'.format(df_gps['cep_km'][idx].values[0]),
                            '<extra></extra>'
                            ]) if len(df_gps[idx]) > 0 else '',
                        # hoverinfo = 'none',
                        legendgroup=legendgroup,
                        opacity = 0.7,
                        marker = dict(
                            color=colors[i],
                            line=dict(
                                color='rgb(0, 0, 0)',
                                width = 0.5,
                                ),
                            size=9, 
                            symbol='cross',
                            ),
                        mode = 'markers',
                        name = 'GPS after ascent',
                        ))

                    if(dive < 0):
                    
                        idx = (df_sbd['dive'] == dive)    
                        figs['position_all'].add_trace(go.Scattergeo(
                            lat = df_sbd['lat'][idx],
                            lon = df_sbd['lon'][idx],
                            #hovertemplate = hovertemplate,
                            hoverinfo = 'none',
                            legendgroup='{}'.format(dive),
                            opacity = 0.8,
                            marker = dict(
                                color='rgb(255,255,255)',
                                line=dict(
                                    color='rgb(0, 0, 0)',
                                    width = 0.5,
                                    ),
                                size=5, 
                                symbol='circle',
                                ),
                            mode = 'markers',
                            name = 'Iridium',
                            ))
                    
                    
                    else:
                    
                        idx = (df_iridium['dive'] == dive)    
                        figs['position_all'].add_trace(go.Scattergeo(
                            lat = df_iridium['lat'][idx],
                            lon = df_iridium['lon'][idx],
                            hovertemplate = '<br>'.join([
                                'Dive <b>{}</b>'.format(dive),
                                'Iridium Composite',
                                HoverTime(df_iridium['dt_str'][idx].values[0]),
                                '%{{lat:.3f}}°N %{{lon:.3f}}°E ± {:.0f} km'.format(df_iridium['cep_km'][idx].values[0]),
                                '<extra></extra>'
                                ]) if len(df_iridium[idx]) > 0 else '',
                            # hoverinfo = 'none',
                            legendgroup=legendgroup,
                            opacity = 0.8,
                            marker = dict(
                                color=colors[i],
                                line=dict(
                                    color='rgb(0, 0, 0)',
                                    width = 0.5,
                                    ),
                                size=9, 
                                symbol='diamond',
                                ),
                            mode = 'markers',
                            name = 'Iridium Composite'
                            ))
                        idx = (df_sbd['dive'] == dive)    
                        figs['position_all'].add_trace(go.Scattergeo(
                            lat = df_sbd['lat'][idx],
                            lon = df_sbd['lon'][idx],
                            #hovertemplate = hovertemplate,
                            hoverinfo = 'none',
                            legendgroup=legendgroup,
                            opacity = 0.8,
                            marker = dict(
                                color=colors[i],
                                line=dict(
                                    color='rgb(0, 0, 0)',
                                    width = 0.5,
                                    ),
                                size=5, 
                                symbol='circle',
                                ),
                            mode = 'markers',
                            name = 'Iridium',
                            ))


                    idx = (df_gps['dive'] == dive) & (df_gps['idx'] == 1)
                    figs['position_gps'].add_trace(go.Scattergeo(
                        lat = df_gps['lat'][idx],
                        lon = df_gps['lon'][idx],
                        hovertemplate = '<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            'GPS before descent',
                            HoverTime(df_gps['dt_str'][idx].values[0], seconds = False),
                            '%{lat:.4f}°N %{lon:.4f}°E',
                            'CEP = {:.3f} km'.format(df_gps['cep_km'][idx].values[0]),
                            '<extra></extra>'
                            ]) if len(df_gps[idx]) > 0 else '',
                        # hoverinfo = None,
                        legendgroup=legendgroup,
                        legendgrouptitle=dict(text='Dive <b>{}</b>'.format(dive)),
                        opacity = 0.7,
                        marker = dict(
                            color=colors[i],
                            line=dict(
                                color='rgb(0, 0, 0)',
                                width = 0.5,
                                ),
                            size=9, 
                            symbol='x',
                            ),
                        mode = 'markers',
                        name = 'GPS before descent',
                        ))
                    idx = (df_gps['dive'] == dive) & (df_gps['idx'] == 3)
                    figs['position_gps'].add_trace(go.Scattergeo(
                        lat = df_gps['lat'][idx],
                        lon = df_gps['lon'][idx],
                        customdata = [ HoverTime(x, seconds = False) for x in df_gps['dt_str'][idx].values ],
                        hovertemplate = '<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            'GPS beacon',
                            '%{customdata}',
                            '%{lat:.4f}°N %{lon:.4f}°E',
                            'CEP = {:.3f} km'.format(df_gps['cep_km'][idx].values[0]),
                            '<extra></extra>'
                            ]) if len(df_gps[idx]) > 0 else '',
                        # hoverinfo = None,
                        legendgroup=legendgroup,
                        legendgrouptitle=dict(text='Dive <b>{}</b>'.format(dive)),
                        opacity = 0.7,
                        marker = dict(
                            color=colors[i],
                            line=dict(
                                color='rgb(0, 0, 0)',
                                width = 0.5,
                                ),
                            size=9, 
                            symbol='star',
                            ),
                        mode = 'markers',
                        name = 'GPS beacon',
                        ))
                    idx = (df_gps['dive'] == dive) & ((df_gps['idx'] == 2) | (df_gps['idx'] == 0))
                    figs['position_gps'].add_trace(go.Scattergeo(
                        lat = df_gps['lat'][idx],
                        lon = df_gps['lon'][idx],
                        hovertemplate = '<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            'GPS after ascent',
                            HoverTime(df_gps['dt_str'][idx].values[0], seconds = False),
                            '%{lat:.4f}°N %{lon:.4f}°E',
                            'CEP = {:.3f} km'.format(df_gps['cep_km'][idx].values[0]),
                            '<extra></extra>'
                            ]) if len(df_gps[idx]) > 0 else '',
                        # hoverinfo = 'none',
                        legendgroup=legendgroup,
                        legendgrouptitle=dict(text='Dive <b>{}</b>'.format(dive)),
                        opacity = 0.7,
                        marker = dict(
                            color=colors[i],
                            line=dict(
                                color='rgb(0, 0, 0)',
                                width = 0.5,
                                ),
                            size=9, 
                            symbol='cross',
                            ),
                        mode = 'markers',
                        name = 'GPS after ascent',
                        ))

                    i=i+1
                
                except Exception as exc:
                    errstr = 'Failed to add traces to profile position plots for float {}, dive {}'.format(float_id, dive)
                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
            
            # The original geo plot is kept as position_geo; 'position' is the plot over
            # bathymetry (PositionBathymetryFigure), when the bathymetry file can be read

            figs['position_geo'] = figs.pop('position')
            figs['position_geo'].update_layout(title=dict(text='{}: Profile Positions (Map)'.format(float_id)))
            t_bathy = time.monotonic()
            try:
                fig_bathy = PositionBathymetryFigure(float_id, df_profiles, dives, colors)
                logger.debug('Float {}: bathymetry position plot built in {:.1f} s'.format(
                    float_id, time.monotonic() - t_bathy))
            except Exception as e:
                fig_bathy = None
                errstr = 'Failed to make the bathymetry position plot for float {}: {}'.format(float_id, e)
                if hasattr(args, 'halt') and args.halt:
                    raise Exception(errstr)
                logger.error(errstr)
            if fig_bathy is not None:
                figs['position'] = fig_bathy

            # Write figures

            for fig in figs.keys():

                # Append meta
                t_write = time.monotonic()
                fig_meta = WritePlotImageFiles(
                    id_str = fig,
                    figure = figs[fig],
                    float_id = float_id,
                    dpath_float = dpath_float,
                    category = 'position',
                    # wide = False,
                    size = 'fig',
                    ts_pos = [0.97, -0.02],
                    showlegend = True if fig == 'position_all' or fig == 'position_gps' else False,
                    static_bare = fig == 'position',
                    )
                if fig in ('position', 'position_geo'):
                    logger.debug('Float {}: {} plot files written in {:.1f} s'.format(
                        float_id, fig, time.monotonic() - t_write))
                if fig_meta is not None:
                    figs_meta.append(fig_meta)
                
            # cleanup
            
            if 'colors' in locals(): del colors
            if 'df_dive' in locals(): del df_dive
            if 'df_gps' in locals(): del df_gps
            if 'df_iridium' in locals(): del df_iridium
            if 'df_profiles' in locals(): del df_profiles
            if 'df_sbd' in locals(): del df_sbd
            if 'dive' in locals(): del dive
            if 'dt_str' in locals(): del dt_str
            if 'fig' in locals(): del fig
            if 'fig_meta' in locals(): del fig_meta
            if 'figs' in locals(): del figs
            if 'hovertemplate' in locals(): del hovertemplate
            if 'i' in locals(): del i
            if 'idx' in locals(): del idx
            if 'legendgroup' in locals(): del legendgroup
            if 'position_aratio' in locals(): del position_aratio
            if 'position_mean' in locals(): del position_mean
            if 'position_mid' in locals(): del position_mid
            if 'position_span' in locals(): del position_span
            if 'rng' in locals(): del rng
            gc.collect()
            
        except Exception as exc:
            errstr = 'Failed to profile position plots for float {}'.format(float_id)
            if hasattr(args, 'halt') and args.halt:
                raise Exception(errstr)
            logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
    
    return figs_meta


def WriteSubmergedDisplacementPlots(float_id, float_aggregate_data, dpath_float, dives, max_dive):
    """Write the submerged displacement plots for one float; return their figure metadata.

    Takes the shared plot-group parameters (float_id, float_aggregate_data, dpath_float, dives,
    max_dive) and uses float_id, float_aggregate_data, dpath_float and dives.

    Plots the 'displacement_submerged' data as displacement_submerged and
    displacement_submerged_velocity (category 'displacement').

    Returns the list of figure metadata dicts from WritePlotImageFiles, empty if there is no
    'displacement_submerged' data. A failure is logged and swallowed unless --halt-on-error (-H) is
    given.
    """
    
    figs_meta = []
    
    if not 'displacement_submerged' in float_aggregate_data or len(float_aggregate_data['displacement_submerged']) < 1:
        logger.warning('No submerged displacement data for float {}'.format(float_id))
    else:
    
        try: 
        
            # Create color range
            
            #colors = list(Color("#33FF33").range_to(Color("#3333FF"), round(len(dives)/2))) + list(Color("#3333FF").range_to(Color("#FF3333"), round(len(dives)/2)+1))
            colors = [colorsys.hsv_to_rgb(x*.666/((len(dives)-1) or 1),.8,1) for x in range(len(dives))][::-1]
            colors = ['rgb'+str(tuple([round(255*y/5)*5 for y in x])) for x in colors]
            colors[len(dives)-1] = 'rgb(0,0,0)'
        
            # Preprocess profile data
                
            df_dives = float_aggregate_data['displacement_submerged']
            
            df_dives.loc[
                (df_dives['speed_mps'] > 2) | (df_dives['dist_m'] > 500000),
                ['speed_mps', 'dist_m']] = np.nan
            
            df_dives = df_dives[(~df_dives['dist_m'].isna()) & (~df_dives['speed_mps'].isna())]
            if len(df_dives) < 1:
                logger.warning('No usable submerged displacement data for float {}'.format(float_id))
                return figs_meta
            
            # Calculate data ranges
            
            rng = dict(
                dist_km     = np.array([0, np.percentile(df_dives['dist_m'].values, [100])[0]/1000]).astype(np.double),
                speed_cmps  = np.array([0, np.percentile(df_dives['speed_mps'].values, [100])[0]*100]).astype(np.double),
                )
            rng['dist_km']    = np.round(rng['dist_km']    + [ 0.00, 10.0], -1)
            rng['speed_cmps'] = np.round(rng['speed_cmps'] + [ 0.00, 10.0], -1)

            
            # Generate Figures
            figs = dict(
                displacement_submerged = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title=dict(text='{}: Submerged Displacement'.format(float_id)),
                        polar=dict(
                            angularaxis = dict(
                                direction='clockwise',
                                rotation=90,
                                gridcolor='rgb(169,169,169)',
                                griddash='dash',
                                gridwidth = 0.5,
                                linecolor='rgb(169,169,169)',
                                linewidth = 0.5,
                                showgrid = True,
                                showline = True,
                                showticklabels = True,
                                tickmode = 'array',
                                ticktext = ['N','','','','','','',''],
                                tickvals = [0, 45, 90, 135, 180, 225, 270, 315],
                                tickfont = dict(
                                    size = 12,
                                    ),
                                ),
                            bgcolor='white',
                            radialaxis = dict(
                                title=dict(
                                    text = 'Distance [km]',
                                    font = dict(
                                        size= 10,
                                        ),
                                    ),
                                autorange=False,
                                angle=22.5,
                                gridcolor='rgb(169,169,169)',
                                griddash='dash',
                                gridwidth = 0.5,
                                linewidth = 1,
                                nticks = 8,
                                range = rng['dist_km'],
                                showgrid = True,
                                showline = False,
                                tickangle = 22.5,
                                tickfont = dict(
                                    size = 10,
                                    ),
                                ),
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            ),
                        # plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=10,t=70,pad=4),
                        )
                    ),
                displacement_submerged_velocity = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title=dict(text='{}: Submerged Velocity'.format(float_id)),
                        polar=dict(
                            angularaxis = dict(
                                direction='clockwise',
                                rotation=90,
                                gridcolor='rgb(169,169,169)',
                                griddash='dash',
                                gridwidth = 0.5,
                                linecolor='rgb(169,169,169)',
                                linewidth = 0.5,
                                showgrid = True,
                                showline = True,
                                showticklabels = True,
                                tickmode = 'array',
                                ticktext = ['N','','','','','','',''],
                                tickvals = [0, 45, 90, 135, 180, 225, 270, 315],
                                tickfont = dict(
                                    size = 12,
                                    ),
                                ),
                            bgcolor='white',
                            radialaxis = dict(
                                title=dict(
                                    text = 'Speed [cm s<sup>−1</sup>]',
                                    font = dict(
                                        size= 10,
                                        ),
                                    ),
                                autorange=False,
                                angle=22.5,
                                gridcolor='rgb(169,169,169)',
                                griddash='dash',
                                gridwidth = 0.5,
                                linewidth = 1,
                                nticks = 8,
                                range = rng['speed_cmps'],
                                showgrid = True,
                                showline = False,
                                tickangle = 22.5,
                                tickfont = dict(
                                    size = 10,
                                    ),
                                ),
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            ),
                        # plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=10,t=70,pad=4),
                        )
                    ),
                )
                
            # Add traces to figures   
            
            i=0
            for dive in dives:
                try: 
                    
                    if dive == 0:
                        i=i+1
                        continue
                
                    df_dive = df_dives[df_dives['dive'] == dive]
                    
                    if len(df_dive) < 1:
                        i=i+1
                        logger.debug('No submerged displacement data for float {}, dive {}'.format(float_id, dive))
                        continue
                    
                    dt1 = df_dive['pos1_dt_str'].values[0]
                    dt1 = dt1[0:10] + ' ' + dt1[11:16] + 'Z'
                    dt2 = df_dive['pos2_dt_str'].values[0]
                    dt2 = dt2[0:10] + ' ' + dt2[11:16] + 'Z'
                        
                    
                    figs['displacement_submerged'].add_trace(go.Scatterpolar(
                        r = [df_dive['dist_m'].values[0]/1000],
                        theta = [ df_dive['azi'].values[0]],
                        hovertemplate = '<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            'θ = %{theta:.0f}°',
                            'dist = %{r:.2f} km',
                            'duration = {:.2f} hours'.format(df_dive['duration_s'].values[0]/3600.),
                            'speed = {:.2f} cm s<sup>−1</sup>'.format(df_dive['speed_mps'].values[0]*100),
                            'pos1 = ',
                            ' {:.4f}°N {:.4f}°E'.format(df_dive['pos1_lat'].values[0], df_dive['pos1_lon'].values[0]),
                            ' ' + dt1,
                            'pos2 = ',
                            ' {:.4f}°N {:.4f}°E'.format(df_dive['pos2_lat'].values[0], df_dive['pos2_lon'].values[0]),
                            ' ' + dt2,
                            '<extra></extra>'
                            ]),
                        # line=dict(
                            # color=colors[i],
                            # width=3,
                            # ),
                        marker=dict(
                            color = [ colors[i] ],
                            size = 10,
                            line = dict(
                                color=[  'black'] ,
                                width=0.3
                                ),
                            ),
                        mode='markers',
                        name = '{}'.format(dive),
                        # opacity=0.7,
                        ))
                    figs['displacement_submerged_velocity'].add_trace(go.Scatterpolar(
                        r = [df_dive['speed_mps'].values[0]*100],
                        theta = [ df_dive['azi'].values[0]],
                        hovertemplate = '<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            'θ = %{theta:.0f}°',
                            'dist = {:.2f} km'.format(df_dive['dist_m'].values[0]/1000),
                            'duration = {:.2f} hours'.format(df_dive['duration_s'].values[0]/3600.),
                            'speed = %{r:.2f} cm s<sup>−1</sup>',
                            'pos1 = ',
                            ' {:.4f}°N {:.4f}°E'.format(df_dive['pos1_lat'].values[0], df_dive['pos1_lon'].values[0]),
                            ' ' + dt1,
                            'pos2 = ',
                            ' {:.4f}°N {:.4f}°E'.format(df_dive['pos2_lat'].values[0], df_dive['pos2_lon'].values[0]),
                            ' ' + dt2,
                            '<extra></extra>',
                            ]),
                        # line=dict(
                            # color=colors[i],
                            # width=3,
                            # ),
                        marker=dict(
                            color = [ colors[i] ],
                            size = 10,
                            line = dict(
                                color=[ 'black'] ,
                                width=0.3
                                ),
                            ),
                        mode='markers',
                        name = '{}'.format(dive),
                        # opacity=0.7,
                        ))
                        
                    del dt1
                    del dt2
                    
                
                except Exception as exc:
                    errstr = 'Failed to add traces to submerged displacement plots for float {}, dive {}'.format(float_id, dive)
                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                i=i+1
                
                
            # Write figures
            
            for fig in figs.keys():
                
                # Append meta
                
                fig_meta = WritePlotImageFiles(
                    id_str = fig, 
                    figure = figs[fig], 
                    float_id = float_id,
                    dpath_float = dpath_float,
                    category = 'displacement',
                    # wide = False,
                    size = 'fig',
                    ts_pos = [1.00, -0.06],
                    showlegend = True,
                    )
                if fig_meta is not None:
                    figs_meta.append(fig_meta)
        
        except Exception as exc:
            errstr = 'Failed to generate submerged displacement plots for float {}'.format(float_id)
            if hasattr(args, 'halt') and args.halt:
                raise Exception(errstr)
            logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
    
    return figs_meta


def WriteSurfaceDisplacementPlots(float_id, float_aggregate_data, dpath_float, dives, max_dive):
    """Write the surface displacement plots for one float; return their figure metadata.

    Takes the shared plot-group parameters (float_id, float_aggregate_data, dpath_float, dives,
    max_dive) and uses float_id, float_aggregate_data, dpath_float and dives.

    Plots the 'displacement_surface' data as displacement_surface and displacement_surface_velocity
    (category 'displacement').

    Returns the list of figure metadata dicts from WritePlotImageFiles, empty if there is no
    'displacement_surface' data. A failure is logged and swallowed unless --halt-on-error (-H) is
    given.
    """
    
    figs_meta = []
    
    if not 'displacement_surface' in float_aggregate_data or len(float_aggregate_data['displacement_surface']) < 1:
        logger.warning('No surface displacement data for float {}'.format(float_id))
    else:
    
        try: 
        
            # Create color range
            
            #colors = list(Color("#33FF33").range_to(Color("#3333FF"), round(len(dives)/2))) + list(Color("#3333FF").range_to(Color("#FF3333"), round(len(dives)/2)+1))
            colors = [colorsys.hsv_to_rgb(x*.666/((len(dives)-1) or 1),.8,1) for x in range(len(dives))][::-1]
            colors = ['rgb'+str(tuple([round(255*y/5)*5 for y in x])) for x in colors]
            colors[len(dives)-1] = 'rgb(0,0,0)'
        
            # Preprocess profile data
                
            df_dives = float_aggregate_data['displacement_surface']
            
            df_dives.loc[
                (df_dives['speed_mps'] > 3) | (df_dives['dist_m'] > 5000),
                ['speed_mps', 'dist_m']] = np.nan
            
            df_dives = df_dives[(~df_dives['dist_m'].isna()) & (~df_dives['speed_mps'].isna())]
            if len(df_dives) < 1:
                logger.warning('No usable surface displacement data for float {}'.format(float_id))
                return figs_meta
            
            # Calculate data ranges
            
            rng = dict(
                dist_m     = np.array([0, np.percentile(df_dives['dist_m'].values, [100])[0]]).astype(np.double),
                speed_cmps  = np.array([0, np.percentile(df_dives['speed_mps'].values, [100])[0]*100]).astype(np.double),
                )
            rng['dist_m']    = np.round(rng['dist_m']    + [ 0.00, 100.0], -2)
            rng['speed_cmps'] = np.round(rng['speed_cmps'] + [ 0.00, 10.00], -1)
            
            # Generate Figures
            figs = dict(
                displacement_surface = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title=dict(text='{}: Surface Displacement'.format(float_id)),
                        polar=dict(
                            angularaxis = dict(
                                direction='clockwise',
                                rotation=90,
                                gridcolor='rgb(169,169,169)',
                                griddash='dash',
                                gridwidth = 0.5,
                                linecolor='rgb(169,169,169)',
                                linewidth = 0.5,
                                showgrid = True,
                                showline = True,
                                showticklabels = True,
                                tickmode = 'array',
                                ticktext = ['N','','','','','','',''],
                                tickvals = [0, 45, 90, 135, 180, 225, 270, 315],
                                tickfont = dict(
                                    size = 12,
                                    ),
                                ),
                            bgcolor='white',
                            radialaxis = dict(
                                title=dict(
                                    text = 'Distance [m]',
                                    font = dict(
                                        size= 10,
                                        ),
                                    ),
                                angle=22.5,
                                autorange = False,
                                gridcolor='rgb(169,169,169)',
                                griddash='dash',
                                gridwidth = 0.5,
                                linewidth = 1,
                                nticks = 8,
                                showgrid = True,
                                showline = False,
                                range = rng['dist_m'],
                                tickangle = 22.5,
                                tickfont = dict(
                                    size = 10,
                                    ),
                                ),
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            ),
                        # plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=10,t=70,pad=4),
                        )
                    ),
                displacement_surface_velocity = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title=dict(text='{}: Surface Velocity'.format(float_id)),
                        polar=dict(
                            angularaxis = dict(
                                direction='clockwise',
                                rotation=90,
                                gridcolor='rgb(169,169,169)',
                                griddash='dash',
                                gridwidth = 0.5,
                                linecolor='rgb(169,169,169)',
                                linewidth = 0.5,
                                showgrid = True,
                                showline = True,
                                showticklabels = True,
                                tickmode = 'array',
                                ticktext = ['N','','','','','','',''],
                                tickvals = [0, 45, 90, 135, 180, 225, 270, 315],
                                tickfont = dict(
                                    size = 12,
                                    ),
                                ),
                            bgcolor='white',
                            radialaxis = dict(
                                title=dict(
                                    text = 'Speed [cm s<sup>−1</sup>]',
                                    font = dict(
                                        size= 10,
                                        ),
                                    ),
                                angle=22.5,
                                autorange=False,
                                gridcolor='rgb(169,169,169)',
                                griddash='dash',
                                gridwidth = 0.5,
                                linewidth = 1,
                                nticks = 8,
                                showgrid = True,
                                showline= False,
                                range=rng['speed_cmps'],
                                tickangle = 22.5,
                                tickfont = dict(
                                    size = 10,
                                    ),
                                ),
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            ),
                        # plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=10,t=70,pad=4),
                        )
                    ),
                )
                
            # Add traces to figures   
                
            i=0
            for dive in dives:
                try: 
                    
                    if dive == 0:
                        i=i+1
                        continue
                
                    df_dive = df_dives[df_dives['dive'] == dive]

                    if len(df_dive) < 1:
                        i=i+1
                        logger.debug('No surface displacement data for float {}, dive {}'.format(float_id, dive))
                        continue

                    dt1 = df_dive['pos1_dt_str'].values[0]
                    dt1 = dt1[0:10] + ' ' + dt1[11:16] + 'Z'
                    dt2 = df_dive['pos2_dt_str'].values[0]
                    dt2 = dt2[0:10] + ' ' + dt2[11:16] + 'Z'

                    figs['displacement_surface'].add_trace(go.Scatterpolar(
                        r = [df_dive['dist_m'].values[0]],
                        theta = [ df_dive['azi'].values[0]],
                        hovertemplate = '<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            'θ = %{theta:.0f}°',
                            'dist = %{r:.0f} m',
                            'duration = {:.0f} minutes'.format(df_dive['duration_s'].values[0]/60.),
                            'speed = {:.1f} cm s<sup>−1</sup>'.format(df_dive['speed_mps'].values[0]*100),
                            'pos1 = ',
                            ' {:.4f}°N {:.4f}°E'.format(df_dive['pos1_lat'].values[0], df_dive['pos1_lon'].values[0]),
                            ' ' + dt1,
                            'pos2 = ',
                            ' {:.4f}°N {:.4f}°E'.format(df_dive['pos2_lat'].values[0], df_dive['pos2_lon'].values[0]),
                            ' ' + dt2,
                            '<extra></extra>'
                            ]),
                        # line=dict(
                            # color=colors[i],
                            # width=3,
                            # ),
                        marker=dict(
                            color = [ colors[i] ],
                            size=10,
                            line = dict(
                                color=[ 'black'] ,
                                width=0.3
                                ),
                            ),
                        mode='markers',
                        name = '{}'.format(dive),
                        # opacity=0.7,
                        ))
                    figs['displacement_surface_velocity'].add_trace(go.Scatterpolar(
                        r = [df_dive['speed_mps'].values[0]*100],
                        theta = [ df_dive['azi'].values[0]],
                        hovertemplate = '<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            'θ = %{theta:.0f}°',
                            'dist = {:.0f} m'.format(df_dive['dist_m'].values[0]),
                            'duration = {:.0f} minutes'.format(df_dive['duration_s'].values[0]/60.),
                            'speed = %{r:.1f} cm s<sup>−1</sup>',
                            'pos1 = ',
                            ' {:.4f}°N {:.4f}°E'.format(df_dive['pos1_lat'].values[0], df_dive['pos1_lon'].values[0]),
                            ' ' + dt1,
                            'pos2 = ',
                            ' {:.4f}°N {:.4f}°E'.format(df_dive['pos2_lat'].values[0], df_dive['pos2_lon'].values[0]),
                            ' ' + dt2,
                            '<extra></extra>'
                            ]),
                        # line=dict(
                            # color=colors[i],
                            # width=3,
                            # ),
                        marker=dict(
                            color = [  colors[i] ],
                            size = 10,
                            line = dict(
                                color=[ 'black'] ,
                                width=0.3
                                ),
                            ),
                        mode='markers',
                        name = '{}'.format(dive),
                        # opacity=0.7,
                        ))
                        
                    del dt1
                    del dt2

                
                except Exception as exc:
                    errstr = 'Failed to add traces to surface displacement plots for float {}, dive {}'.format(float_id, dive)
                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                i=i+1
                
                
            # Write figures
            
            for fig in figs.keys():
                
                # Append meta
                
                fig_meta = WritePlotImageFiles(
                    id_str = fig, 
                    figure = figs[fig], 
                    float_id = float_id,
                    dpath_float = dpath_float,
                    category = 'displacement',
                    # wide = False,
                    size = 'fig',
                    ts_pos = [1.00, -0.06],
                    showlegend = True,
                    )
                if fig_meta is not None:
                    figs_meta.append(fig_meta)
        
        except Exception as exc:
            errstr = 'Failed to generate surface displacement plots for float {}'.format(float_id)
            if hasattr(args, 'halt') and args.halt:
                raise Exception(errstr)
            logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
    
    return figs_meta


def WriteTrajectoryPlots(float_id, float_aggregate_data, dpath_float, dives, max_dive):
    """Write the pressure-time trajectory plots for one float; return their figure metadata.

    Takes the shared plot-group parameters (float_id, float_aggregate_data, dpath_float, dives,
    max_dive) and uses float_id, float_aggregate_data and dpath_float.

    Plots the 'ascent', 'descent', 'drift' and 'surface' pressures of dives 1 and later, with the
    GPS fixes and SBD messages at the surface, as trajectory (category 'trajectory'; size figWideL
    if the deepest pressure is over 500 dBar, else figWide). Out-of-range pressures are set to NaN
    in the aggregate DataFrames themselves, so later plot groups see them as NaN.

    The drift target line is the target drift pressure DTD<MPS> of each dive's mission phase MPS
    from the 'mission' data (DTD0 or DTD on firmware without phases; MPS outside 0-9, such as 255
    before a mission is loaded, and targets outside 0-7000 dBar are ignored). The phase is
    reported from before the dive's phase switch, so when MPC >= MNM<MPS> the phase rolls over to
    the next phase MNS<MPS>. The line is one stepped line for dives 1 and later, changing at the
    start of each dive's descent and ending at the start of the last dive's ascent (or its last
    drift sample); dives without mission parameters keep the previous target.

    The bathymetry line, labeled "Bathymetry (ETOPO 2022)", is the seafloor pressure at the GPS
    fixes of dives 1 and later, interpolated bilinearly from ETOPO (--bathymetry, -b) by
    BathymetryPressure; it is left out if the bathymetry file can't be read.

    Returns the list of figure metadata dicts from WritePlotImageFiles, empty if there is no
    'ascent' and no 'descent' data. A failure is logged and swallowed unless --halt-on-error (-H) is
    given.
    """
    
    figs_meta = []
    
    if (not 'ascent' in float_aggregate_data or len(float_aggregate_data['ascent']) < 1) and (not 'descent' in float_aggregate_data or len(float_aggregate_data['descent']) < 1):
        logger.warning('No trajectory data for float {}'.format(float_id))
    else:
    
        try:
        
            # Preprocess data
            
            df_ascent = float_aggregate_data['ascent']
            df_descent = float_aggregate_data['descent']
            df_surface = float_aggregate_data['surface']
            df_drift = float_aggregate_data['drift']
            df_gps = ValidGps(float_aggregate_data['gps'])
            df_sbd = float_aggregate_data['sbd']
           
            df_ascent.loc[
                    (df_ascent['pres'] <= -5 ) | (df_ascent['pres'] >= 3000) | df_ascent['pres'].isna(),
                    ['pres','dt_str']] = np.nan
            df_descent.loc[
                    (df_descent['pres'] <= -5 ) | (df_descent['pres'] >= 3000) | df_descent['pres'].isna(),
                    ['pres','dt_str']] = np.nan
            df_drift.loc[
                    (df_drift['pres'] <= -5 ) | (df_drift['pres'] >= 3000) | df_drift['pres'].isna(),
                    ['pres','dt_str']] = np.nan
            df_surface.loc[
                    (df_surface['pres'] <= -5 ) | (df_surface['pres'] >= 600) | df_surface['pres'].isna(),
                    ['pres','dt_str']] = np.nan
                    
            df_ascent = df_ascent[df_ascent['dive'] >= 0]   # dive 0 (diagnostic) included
            df_descent = df_descent[df_descent['dive'] >= 0]
            df_surface = df_surface[df_surface['dive'] >= 0]
            df_drift = df_drift[df_drift['dive'] >= 0]

            # Seafloor pressure at the GPS fixes of dives 0 (diagnostic) and later

            df_bathy = df_gps[df_gps['lat'].between(-90, 90) & df_gps['lon'].between(-360, 360)
                              & ~((df_gps['lat'] == 0) & (df_gps['lon'] == 0)) & (df_gps['dt_epoch'] > 0)
                              & (df_gps['dive'] >= 0)]
            df_bathy = df_bathy.sort_values('dt_epoch')
            bathy_pres = BathymetryPressure(df_bathy['lat'].values, df_bathy['lon'].values) if len(df_bathy) else None

            # Calculate ranges
           
            rng = dict(
                pres = np.array([
                    np.max([
                        np.max(df_ascent['pres'][~df_ascent['pres'].isna()].values) if len(df_ascent['pres'][~df_ascent['pres'].isna()]) else -10, 
                        np.max(df_descent['pres'][~df_descent['pres'].isna()].values) if len(df_descent['pres'][~df_descent['pres'].isna()]) else -10,
                        np.max(df_drift['pres'][~df_drift['pres'].isna()].values) if len(df_drift['pres'][~df_drift['pres'].isna()]) else -10,
                        np.max(df_surface['pres'][~df_surface['pres'].isna()].values) if len(df_surface['pres'][~df_surface['pres'].isna()]) else -10,
                        ]), 
                    -10
                    ]).astype(np.double),
                time = np.array([
                    np.min([
                        np.min(df_ascent['dt_epoch'][df_ascent['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)].values) if len(df_ascent['dt_epoch'][df_ascent['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)]) else 9999999999,
                        np.min(df_descent['dt_epoch'][df_descent['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)].values) if len(df_descent['dt_epoch'][df_descent['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)]) else 9999999999,
                        np.min(df_drift['dt_epoch'][df_drift['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)].values) if len(df_drift['dt_epoch'][df_drift['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)]) else 9999999999,
                        np.min(df_surface['dt_epoch'][df_surface['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)].values) if len(df_surface['dt_epoch'][df_surface['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)]) else 9999999999,                                            
                        ]),
                    np.max([
                        np.max(df_ascent['dt_epoch'][df_ascent['dt_epoch'] > 0].values) if len(df_ascent['dt_epoch'][df_ascent['dt_epoch'] > 0]) else 0,
                        np.max(df_descent['dt_epoch'][df_descent['dt_epoch'] > 0].values) if len(df_descent['dt_epoch'][df_descent['dt_epoch'] > 0]) else 0,
                        np.max(df_drift['dt_epoch'][df_drift['dt_epoch'] > 0].values) if len(df_drift['dt_epoch'][df_drift['dt_epoch'] > 0]) else 0,
                        np.max(df_surface['dt_epoch'][df_surface['dt_epoch'] > 0].values) if len(df_surface['dt_epoch'][df_surface['dt_epoch'] > 0]) else 0,                                            
                        ]),
                    ])
                )
            rng['pres']   = np.round(rng['pres']   + [ 5.00, 0.00], 0)

            rng['time'] = np.round(rng['time'] + [(rng['time'][1] - rng['time'][0]) * -0.03, (rng['time'][1] - rng['time'][0]) * +0.03] + [-21600, +21600])
            rng['time'] = [ DateTime().dt_from_epoch(x).dt_str for x in rng['time'] ]

            
            # Generate Figures
            
            figs = dict(
                trajectory = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title=dict(text='{}: Trajectory'.format(float_id)),
                        xaxis=dict(
                            title='',
                            autorange=False,
                            range=rng['time'],
                            ),
                        yaxis=dict(
                            title='Pressure [dBar]',
                            autorange=False,
                            range=rng['pres'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                )

            # Add seafloor trace (background): ETOPO depth at the GPS fixes, as pressure

            if bathy_pres is not None and np.any(~np.isnan(bathy_pres)):
                figs['trajectory'].add_trace(go.Scatter(
                    x=df_bathy['dt_str'],
                    y=bathy_pres,
                    customdata=np.stack(
                        (   df_bathy['dive'],
                            df_bathy['lat'],
                            df_bathy['lon'],
                            ),
                        -1),
                    hovertemplate='<br>'.join([
                        'Dive <b>%{customdata[0]}</b>: Bathymetry (' + bathymetry['name'] + ')',
                        '%{x|%Y-%m-%d %H:%M}Z',
                        'p = %{y:.1f} dBar',
                        '%{customdata[1]:.4f}°N %{customdata[2]:.4f}°E',
                        '<extra></extra>',
                        ]),
                    line=dict(
                        color='rgb(0,0,0)',
                        width=1.5,
                        ),
                    mode='lines',
                    name='Bathymetry (' + bathymetry['name'] + ')',
                    opacity=1.0,
                    ))

            # Add target drift pressure trace (background): DTD<n> for the current
            # mission phase MPS, or DTD on firmware without phases, as one continuous
            # stepped line that changes at the start of descent of each dive and ends at
            # the start of the last ascent, for dives 1 and later. Dives without mission
            # parameters keep the last reported target.

            targets = {}
            df_mission = float_aggregate_data.get('mission')
            if df_mission is not None:
                for _, mrow in df_mission.iterrows():
                    # Skip unset configurations (MPS 255, DTD 65535) sent before a mission is loaded
                    mps = pd.to_numeric(mrow.get('MPS'), errors = 'coerce')
                    if pd.notna(mps) and not 0 <= mps <= 9:
                        continue
                    # The phase is reported from before the dive's phase switch: once the
                    # phase's cycle count is used up (MPC >= MNM<n>), the dive drifts in the
                    # next phase MNS<n>.
                    if pd.notna(mps):
                        mnm, mns, mpc = (pd.to_numeric(mrow.get(k), errors = 'coerce')
                                         for k in ('MNM{:d}'.format(int(mps)), 'MNS{:d}'.format(int(mps)), 'MPC'))
                        if pd.notna(mnm) and pd.notna(mns) and pd.notna(mpc) and mpc >= mnm and 0 <= mns <= 9:
                            mps = mns
                    keys = (['DTD{:d}'.format(int(mps))] if pd.notna(mps) else []) + ['DTD0', 'DTD']
                    value = next((pd.to_numeric(mrow[k], errors = 'coerce') for k in keys if k in mrow and pd.notna(pd.to_numeric(mrow[k], errors = 'coerce'))), None)
                    if value is not None and 0 < value < 7000:
                        targets[int(mrow['dive'])] = float(value)

            target_x, target_y, target_dive = [], [], []
            if targets:
                t_start = pd.concat([df_descent, df_drift])
                t_start = t_start[(t_start['dive'] >= 1) & (t_start['dt_epoch'] > 0) & t_start['pres'].notna()].groupby('dive')['dt_epoch'].min()
                t_end_ascent = df_ascent[(df_ascent['dt_epoch'] > 0) & df_ascent['pres'].notna()].groupby('dive')['dt_epoch'].min()
                t_end_drift = df_drift[(df_drift['dt_epoch'] > 0) & df_drift['pres'].notna()].groupby('dive')['dt_epoch'].max()
                for dive_num, t0 in t_start.sort_values().items():
                    prior = [d for d in targets if d <= dive_num]
                    target = targets[np.max(prior)] if prior else targets[np.min(list(targets))]
                    target_x.append(DateTime().dt_from_epoch(t0).dt_str)
                    target_y.append(target)
                    target_dive.append(dive_num)
                if target_x:
                    t1 = t_end_ascent.get(target_dive[-1], t_end_drift.get(target_dive[-1]))
                    if t1 is not None and t1 > t_start[target_dive[-1]]:
                        target_x.append(DateTime().dt_from_epoch(t1).dt_str)
                        target_y.append(target_y[-1])
                        target_dive.append(target_dive[-1])

            if target_x:
                figs['trajectory'].add_trace(go.Scatter(
                    x=target_x,
                    y=target_y,
                    customdata=target_dive,
                    hovertemplate='<br>'.join([
                        'Dive <b>%{customdata}</b>: Drift Target',
                        'p = %{y:.1f} dBar',
                        '<extra></extra>',
                        ]),
                    line=dict(
                        color='rgb(190,190,190)',
                        width=1.0,
                        dash='dash',
                        shape='hv',
                        ),
                    mode='lines',
                    name='Drift Target',
                    opacity=1.0,
                    ))

            # Add satcom traces

            figs['trajectory'].add_trace(go.Scatter(
                x=df_sbd['dt_str'],
                y=[-0.5]*len(df_sbd),
                customdata=np.stack(
                    (   df_sbd['dive'], 
                        df_sbd['momsn'],
                        df_sbd['pid'],
                        df_sbd['size_b'],
                        ), 
                    -1),
                hovertemplate='<br>'.join([
                    'Dive <b>%{customdata[0]}</b>: Iridium',
                    '%{x|%Y-%m-%d %H:%M:%S}Z',
                    'MOMSN = %{customdata[1]}',
                    'PID = %{customdata[2]}',
                    'size = %{customdata[3]} bytes',
                    '<extra></extra>',
                    ]),
                mode='markers',
                marker=dict(
                    color='rgb(69,255,255)',
                    line=dict(
                        color='rgb(69,255,255)',
                        width=2.0,
                        ),
                    size=8,
                    symbol='x-thin',
                    ),
                name='Iridium',
                opacity=0.8,
                ))

            figs['trajectory'].add_trace(go.Scatter(
                x=df_gps['dt_str'],
                y=[-0.5]*len(df_gps),
                customdata=np.stack(
                    (   df_gps['dive'], 
                        df_gps['lat'],
                        df_gps['lon'],
                        ), 
                    -1),
                hovertemplate='<br>'.join([
                    'Dive <b>%{customdata[0]}</b>: GPS',
                    '%{x|%Y-%m-%d %H:%M}Z',
                    '%{customdata[1]:.4f}°N %{customdata[2]:.4f}°E',
                    '<extra></extra>',
                    ]),
                mode='markers',
                marker=dict(
                    color='rgb(255,69,255)',
                    line=dict(
                        color='rgb(255,69,255)',
                        width=1.5,
                        ),
                    size=7,
                    symbol='cross-thin',
                    ),
                name='GPS',
                opacity=0.8,
                ))
            
            # Add traces
            
            figs['trajectory'].add_trace(go.Scatter(
                x=df_ascent['dt_str'],
                y=df_ascent['pres'],
                customdata=df_ascent['dive'],
                hovertemplate='<br>'.join([
                    'Dive <b>%{customdata}</b>: Ascent',
                    '%{x|%Y-%m-%d %H:%M:%S}Z',
                    'p = %{y:.1f} dBar',
                    '<extra></extra>',
                    ]),
                line=dict(
                    color="rgb(255,69,69)",
                    width=1.0,
                    ),
                mode='lines',
                name='Ascent',
                opacity=0.8,
                ))
            figs['trajectory'].add_trace(go.Scatter(
                x=df_descent['dt_str'],
                y=df_descent['pres'],
                customdata=df_descent['dive'],
                hovertemplate='<br>'.join([
                    'Dive <b>%{customdata}</b>: Descent',
                    '%{x|%Y-%m-%d %H:%M:%S}Z',
                    'p = %{y:.1f} dBar',
                    '<extra></extra>',
                    ]),
                line=dict(
                    color="rgb(69,255,69)",
                    width=1.0,
                    ),
                mode='lines',
                name='Descent',
                opacity=0.8,
                ))
            figs['trajectory'].add_trace(go.Scatter(
                x=df_drift['dt_str'],
                y=df_drift['pres'],
                customdata=df_drift['dive'],
                hovertemplate='<br>'.join([
                    'Dive <b>%{customdata}</b>: Park/Drift',
                    '%{x|%Y-%m-%d %H:%M:%S}Z',
                    'p = %{y:.1f} dBar',
                    '<extra></extra>',
                    ]),
                line=dict(
                    color="rgb(69,69,255)",
                    width=1.0,
                    ),
                mode='lines',
                name='Park/Drift',
                opacity=0.8,
                ))
            figs['trajectory'].add_trace(go.Scatter(
                x=df_surface['dt_str'],
                y=df_surface['pres'],
                customdata=df_surface['dive'],
                hovertemplate='<br>'.join([
                    'Dive <b>%{customdata}</b>: Surface',
                    '%{x|%Y-%m-%d %H:%M:%S}Z',
                    'p = %{y:.1f} dBar',
                    '<extra></extra>',
                    ]),
                line=dict(
                    color='rgb(122,122,122)',
                    width=1.0
                    ),
                mode='lines+markers',
                marker=dict(
                    line=dict(
                        color='rgba(122,122,122,0.1)',
                        width=1.0
                        ),
                    size=5,
                    symbol='circle-open',
                    color="rgb(122,122,122)"
                    ),
                name='Surface',
                opacity=0.8,
                ))
                

            
            # Write plot files
            
            for fig in figs.keys():

                fig_meta = WritePlotImageFiles(
                    id_str = fig, 
                    figure = figs[fig], 
                    float_id = float_id,
                    dpath_float = dpath_float,
                    category = 'trajectory',
                    # wide = True,
                    size = 'figWideL' if rng['pres'][0] > 500 else 'figWide',
                    ts_pos = [1, -.06],
                    showlegend = True,
                    )
                if fig_meta is not None:
                    figs_meta.append(fig_meta)
            
            # Cleanup
            
            if 'df_ascent' in locals(): del df_ascent
            if 'df_descent' in locals(): del df_descent
            if 'df_drift' in locals(): del df_drift
            if 'df_gps' in locals(): del df_gps
            if 'df_sbd' in locals(): del df_sbd
            if 'df_surface' in locals(): del df_surface
            if 'df_bathy' in locals(): del df_bathy
            if 'fig' in locals(): del fig
            if 'fig_meta' in locals(): del fig_meta
            if 'figs' in locals(): del figs
            if 'rng' in locals(): del rng
            gc.collect()
                    
        except Exception as exc:
            errstr = 'Failed to generate trajectory plots for float {}'.format(float_id)
            if hasattr(args, 'halt') and args.halt:
                raise Exception(errstr)
            logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
    
    return figs_meta


def WriteCycleTimingPlots(float_id, float_aggregate_data, dpath_float, dives, max_dive):
    """Write the cycle timing plots for one float; return their figure metadata.

    Takes the shared plot-group parameters (float_id, float_aggregate_data, dpath_float, dives,
    max_dive) and uses float_id, float_aggregate_data and dpath_float.

    Plots the 'cycle_timing' data as cycle_timing, the stacked duration of each cycle phase per dive
    (category 'cycle_timing').

    Returns the list of figure metadata dicts from WritePlotImageFiles, empty if there is no
    'cycle_timing' data. A failure is logged and swallowed unless --halt-on-error (-H) is given.
    """
    
    figs_meta = []
    
    if not 'cycle_timing' in float_aggregate_data or len(float_aggregate_data['cycle_timing']) < 1:
        logger.warning('No cycle timing data for float {}'.format(float_id))
    else:
    
        try: 
        
            # Preprocess
        
            df_ct = float_aggregate_data['cycle_timing']
            df_ct = df_ct[ df_ct['dive'] >= 0 ]
        
            # df_ct = df_ct[df_ct['dive'] > 0]
            # df_ct = df_ct[df_ct['surface_duration_s'] > 0]
        
            # Generate figures
            
            figs = dict(
                cycle_timing = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title=dict(text='{}: Dive Cycle Duration'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            ),
                        yaxis=dict(
                            title='Duration [hours]',
                            # autorange=False,
                            # range=rng['pres'],
                            ),
                        bargap=0,
                        barmode='stack',
                        legend=dict(
                            title='Cycle Phase',
                            traceorder='reversed',
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x unified',
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                )
                
            # Add traces to figures
            


            figs['cycle_timing'].add_trace(go.Bar(
                x = df_ct['dive'],
                y = df_ct['descent_duration_s']/3600,
                customdata = [ DateTime.duration_to_hhmmss_str(x) for x in df_ct['descent_duration_s'].values ],
                hovertemplate='<br>'.join([
                    'Descent: Δt = %{y:.2f} hours (%{customdata})',
                    '<extra></extra>',
                    # 'starting %{customdata|%Y-%m-%d %H:%M:%S}Z'
                    ]),
                marker = dict(
                    color="rgb(99,222,99)",
                    line = dict(
                        color='rgb(255,255,255)',
                        width=0.3,
                        )
                    ),
                name = 'Descent',
                # opacity=0.8,
                ))
            figs['cycle_timing'].add_trace(go.Bar(
                x = df_ct['dive'],
                y = df_ct['drift_duration_s']/3600,
                customdata = [ DateTime.duration_to_hhmmss_str(x) for x in df_ct['drift_duration_s'].values ],
                hovertemplate='<br>'.join([
                    'Park/Drift: Δt = %{y:.2f} hours (%{customdata})',
                    '<extra></extra>',
                    # 'starting %{customdata|%Y-%m-%d %H:%M:%S}Z'
                    ]),
                marker = dict(
                    color="rgb(99,99,222)",
                    line = dict(
                        color='rgb(255,255,255)',
                        width=0.3,
                        )
                    ),
                name = 'Park/Drift',
                # opacity=0.8,
                ))
            figs['cycle_timing'].add_trace(go.Bar(
                x = df_ct['dive'],
                y = df_ct['ascent_duration_s']/3600,
                customdata = [ DateTime.duration_to_hhmmss_str(x) for x in df_ct['ascent_duration_s'].values ],
                hovertemplate='<br>'.join([
                    'Ascent: Δt = %{y:.2f} hours (%{customdata})',
                    '<extra></extra>',
                    # 'starting %{customdata|%Y-%m-%d %H:%M:%S}Z'
                    ]),
                marker = dict(
                    color="rgb(222,99,99)",
                    line = dict(
                        color='rgb(255,255,255)',
                        width=0.3,
                        )
                    ),
                name = 'Ascent',
                # opacity=0.8,
                ))
            figs['cycle_timing'].add_trace(go.Bar(
                x = df_ct['dive'],
                y = df_ct['surface_duration_s']/3600,
                customdata = [ DateTime.duration_to_hhmmss_str(x) for x in df_ct['surface_duration_s'].values ],
                # customdata = np.stack(
                    # (   np.round((df_ct['surface_duration_s']/60).astype(np.double), 1),
                        # df_ct['surface_dt_str'],
                        # ), -1),
                hovertemplate='<br>'.join([
                    'Surface: Δt = %{y:.2f} hours (%{customdata})',
                    '<extra></extra>',
                    # 'starting %{customdata[1]|%Y-%m-%d %H:%M:%S}Z'
                    ]),
                marker = dict(
                    color='rgb(122,122,122)',
                    line = dict(
                        color='rgb(255,255,255)',
                        width=0.3,
                        )
                    ),
                name = 'Surface',
                # opacity=0.8,
                )) 
            figs['cycle_timing'].add_trace(go.Scatter(
                x = df_ct['dive'],
                y = df_ct['total_duration_s']/3600,
                customdata = [ DateTime.duration_to_hhmmss_str(x) for x in df_ct['total_duration_s'].values ],
                hovertemplate='Total: <b>Δt = %{y:.2f} hours (%{customdata})</b><extra></extra>',
                mode = 'markers',
                marker = dict(size=0, opacity=0),
                name = 'Total',
                showlegend= False,
                ))
               

                
            # Write figures
            
            for fig in figs.keys():
                
                # Append meta
                
                fig_meta = WritePlotImageFiles(
                    id_str = fig, 
                    figure = figs[fig], 
                    float_id = float_id,
                    dpath_float = dpath_float,
                    category = 'cycle_timing',
                    # wide = False,
                    size = 'figWideS',
                    ts_pos = [1.00, -0.06],
                    showlegend = True,
                    )
                if fig_meta is not None:
                    figs_meta.append(fig_meta)
            
            
          
            
        except Exception as exc:
            errstr = 'Failed to cycle plots for float {}'.format(float_id)
            if hasattr(args, 'halt') and args.halt:
                raise Exception(errstr)
            logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
    
    return figs_meta


def WriteProfilePlots(float_id, float_aggregate_data, dpath_float, dives, max_dive):
    """Write the aggregate profile plots for one float; return their figure metadata.

    Takes the shared plot-group parameters (float_id, float_aggregate_data, dpath_float, dives,
    max_dive) and uses float_id, float_aggregate_data, dpath_float and dives.

    Plots the 'profile' data (with 'profile_position' for the profile times) as profile_temp,
    profile_saln, profile_dens, profile_sigma0, profile_ts and profile_num_bins (category
    'profile').

    Returns the list of figure metadata dicts from WritePlotImageFiles, empty if there is no
    'profile' data. A failure is logged and swallowed unless --halt-on-error (-H) is given.
    """
    
    figs_meta = []
    
    if not 'profile' in float_aggregate_data or len(float_aggregate_data['profile']) < 1:
        logger.warning('No profile data for float {}'.format(float_id))
    else:
    
        try: 
        
            # Create color range
            
            #colors = list(Color("#33FF33").range_to(Color("#3333FF"), round(len(dives)/2))) + list(Color("#3333FF").range_to(Color("#FF3333"), round(len(dives)/2)+1))
            colors = [colorsys.hsv_to_rgb(x*.666/((len(dives)-1) or 1),.8,1) for x in range(len(dives))][::-1]
            colors = ['rgb'+str(tuple([round(255*y/5)*5 for y in x])) for x in colors]
            colors[len(dives)-1] = 'rgb(0,0,0)'
            
            # Preprocess profile data
            
            
            df_profiles = float_aggregate_data['profile']
            df_profiles.loc[
                (df_profiles['pres'] < 2 )|(df_profiles['pres'] >= 3000)|df_profiles['pres'].isna(),
                ['pres','dens','sigma0']] = np.nan
            df_profiles = df_profiles[~df_profiles['pres'].isna()]
            df_profiles.loc[
                (df_profiles['saln'] <= 20 )|(df_profiles['saln'] >= 40)|df_profiles['saln'].isna(),
                ['saln','dens','sigma0']] = np.nan
            df_profiles.loc[
                (df_profiles['temp'] <= -5 )|(df_profiles['temp'] >= 40)|df_profiles['temp'].isna(),
                ['temp','dens','sigma0']] = np.nan
                
            if len(df_profiles) < 1 or not df_profiles['temp'].notna().any():
                logger.warning('No usable profile data for float {}'.format(float_id))
                return figs_meta

            df_profiles_gb = df_profiles[['dive','pres']].groupby(['dive'])
             
            # Calculate data ranges
            
            rng = dict(
                dens   = RangePercentile(df_profiles['dens'].values, [1, 99]),
                pres   = np.array([np.max(df_profiles['pres'][~df_profiles['pres'].isna()].values), 0 ]).astype(np.double),
                saln   = RangePercentile(df_profiles['saln'].values, [1, 99]),
                sigma0 = RangePercentile(df_profiles['sigma0'].values, [1, 99]),
                temp   = np.percentile(df_profiles['temp'][~df_profiles['temp'].isna()].values, [1, 99]).astype(np.double),
                )
            rng['dens']   = np.round(rng['dens']   + [-1.00, 1.00], 1)
            rng['pres']   = np.round(rng['pres']   + [ 1.00, 0.00], 0)
            rng['saln']   = np.round(rng['saln']   + [-0.95, 0.95], 2)
            rng['sigma0'] = np.round(rng['sigma0'] + [-0.50, 0.50], 1)
            rng['temp']   = np.round(rng['temp']   + [-1.00, 1.00], 1)
            
            # Generate Figures
            
            figs = dict(
                profile_dens = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title=dict(text='{}: In-situ Density Profiles'.format(float_id)),
                        xaxis=dict(
                            title='In-situ Density Anomaly, ρ - 1000 [kg m<sup>−3</sup>]',
                            autorange=False,
                            range=rng['dens'],
                            ),
                        yaxis=dict(
                            title='Pressure [dBar]',
                            autorange=False,
                            range=rng['pres'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                profile_saln = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title=dict(text='{}: Salinity Profiles'.format(float_id)),
                        xaxis=dict(
                            title='Salinity [PSU]',
                            autorange=False,
                            range=rng['saln'],
                            ),
                        yaxis=dict(
                            title='Pressure [dBar]',
                            autorange=False,
                            range=rng['pres'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                profile_sigma0 = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title=dict(text='{}: Potential Density Profiles'.format(float_id)),
                        xaxis=dict(
                            title='Potential Density Anomaly, σ<sub>Θ</sub> [kg m<sup>−3</sup>]',
                            autorange=False,
                            range=rng['sigma0'],
                            ),
                        yaxis=dict(
                            title='Pressure [dBar]',
                            autorange=False,
                            range=rng['pres'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                profile_temp = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Temperature Profiles'.format(float_id)),
                        xaxis=dict(
                            title='Temperature [°C]',
                            autorange=False,
                            range=rng['temp'],
                            ),
                        yaxis=dict(
                            title='Pressure [dBar]',
                            autorange=False,
                            range=rng['pres'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                profile_ts = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title=dict(text='{}: T-S Profiles'.format(float_id)),
                        xaxis=dict(
                            title='Salinity [PSU]',
                            autorange=False,
                            range=rng['saln'],
                            ),
                        yaxis=dict(
                            title='Temperature [°C]',
                            autorange=False,
                            range=rng['temp'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                profile_num_bins = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title=dict(text='{}: No. Profile Bins'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            # autorange=False,
                            # range=rng['saln'],
                            ),
                        yaxis=dict(
                            title='Bins',
                            # autorange=False,
                            # range=rng['temp'],
                            ),
                        bargap=0,
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        # legend=dict(
                            # title='Dive',
                            # ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
            )
            
            # Add traces to figures
            
            i=0
            for dive in dives:
                try: 
            
                    df_dive = df_profiles[df_profiles['dive'] == dive]
                    
                    if len(df_dive) < 1:
                        i=i+1
                        logger.debug('No profile data for float {}, dive {}'.format(float_id, dive))
                        continue
                    
                    dt_str = ''
                    df_position = float_aggregate_data['profile_position'][float_aggregate_data['profile_position']['dive'] == dive]
                    if len(df_position) > 0:
                        dt_str = df_position['dt_str'].values[0]
                        dt_str = dt_str[0:10] + ' ' + dt_str[11:16] + 'Z'
                        
                    figs['profile_dens'].add_trace(go.Scatter(
                        x=df_dive['dens'],
                        y=df_dive['pres'],
                        customdata=np.stack((df_dive['temp'], df_dive['saln'], df_dive['sigma0']), -1),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>: Profile'.format(dive),
                            *([dt_str] if dt_str else []),
                            'p = %{y:.1f} dBar',
                            'S = %{customdata[1]:.3f} PSU',
                            'T = %{customdata[0]:.3f} °C',
                            'ρ − 1000 = %{x:.2f} kg m<sup>−3</sup>',
                            'σ<sub>Θ</sub> = %{customdata[2]:.2f} kg m<sup>−3</sup>',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color=colors[i],
                            width=2 if dive == dives[-1] else 1.2,
                            ),
                        mode='lines',
                        name='{}'.format(dive),
                        ))
                    figs['profile_saln'].add_trace(go.Scatter(
                        x=df_dive['saln'],
                        y=df_dive['pres'],
                        customdata=np.stack((df_dive['temp'], df_dive['sigma0']), -1),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>: Profile'.format(dive),
                            *([dt_str] if dt_str else []),
                            'p = %{y:.1f} dBar',
                            'S = %{x:.3f} PSU',
                            'T = %{customdata[0]:.3f} °C',
                            'σ<sub>Θ</sub> = %{customdata[1]:.2f} kg m<sup>−3</sup>',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color=colors[i],
                            width=2 if dive == dives[-1] else 1.2,
                            ),
                        mode='lines',
                        name='{}'.format(dive),
                        ))
                    figs['profile_temp'].add_trace(go.Scatter(
                        x=df_dive['temp'],
                        y=df_dive['pres'],
                        customdata=np.stack((df_dive['saln'], df_dive['sigma0']), -1),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>: Profile'.format(dive),
                            *([dt_str] if dt_str else []),
                            'p = %{y:.1f} dBar',
                            'S = %{customdata[0]:.3f} PSU',
                            'T = %{x:.3f} °C',
                            'σ<sub>Θ</sub> = %{customdata[1]:.2f} kg m<sup>−3</sup>',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color=colors[i],
                            width=2 if dive == dives[-1] else 1.2,
                            ),
                        mode='lines',
                        name='{}'.format(dive),
                        ))
                    figs['profile_sigma0'].add_trace(go.Scatter(
                        x=df_dive['sigma0'],
                        y=df_dive['pres'],
                        customdata=np.stack((df_dive['temp'], df_dive['saln']), -1),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>: Profile'.format(dive),
                            *([dt_str] if dt_str else []),
                            'p = %{y:.1f} dBar',
                            'S = %{customdata[1]:.3f} PSU',
                            'T = %{customdata[0]:.3f} °C',
                            'σ<sub>Θ</sub> = %{x:.2f} kg m<sup>−3</sup>',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color=colors[i],
                            width=2 if dive == dives[-1] else 1.2,
                            ),
                        mode='lines',
                        name='{}'.format(dive),
                        ))
                    figs['profile_ts'].add_trace(go.Scatter(
                        x=df_dive['saln'],
                        y=df_dive['temp'],
                        customdata=np.stack((df_dive['pres'], df_dive['sigma0']), -1),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>: Profile'.format(dive),
                            *([dt_str] if dt_str else []),
                            'p = %{customdata[0]:.1f} dBar',
                            'S = %{x:.3f} PSU',
                            'T = %{y:.3f} °C',
                            'σ<sub>Θ</sub> = %{customdata[1]:.2f} kg m<sup>−3</sup>',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color=colors[i],
                            width=2 if dive == dives[-1] else 1.2,
                            ),
                        mode='lines',
                        name='{}'.format(dive),
                        ))
                        
                except Exception as exc:
                    errstr = 'Failed to add traces to profile plots for float {}, dive {}'.format(float_id, dive)
                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                i=i+1
                
            figs['profile_num_bins'].add_trace(go.Bar(
                x=df_profiles_gb.count().index.values,
                y=df_profiles_gb.count()['pres'],
                hovertemplate='<br>'.join([
                    'Dive <b>%{x}</b>: Profile',
                    '%{y:.0f} bins',
                    '<extra></extra>',
                    ]),
                marker=dict(
                    color='rgb(220,220,220)',
                    line=dict(
                        color='rgb(188, 188, 188)',
                        width=0.5,
                        ),
                    ),
                showlegend=False,
                ))   
            
            # Write plot files
            
            fig_size = dict(
                profile_num_bins = 'figWideXS'
                )
            
            if not np.isfinite(rng['saln']).all():
                DropFigures(figs, ['profile_saln', 'profile_dens', 'profile_sigma0', 'profile_ts'], 'No salinity', float_id)
            for fig in list(figs.keys()):
                
                # Append meta
                
                fig_meta = WritePlotImageFiles(
                    id_str = fig, 
                    figure = figs[fig], 
                    float_id = float_id,
                    dpath_float = dpath_float,
                    category = 'profile',
                    size = fig_size[fig] if fig in fig_size.keys() else 'fig',
                    ts_pos = [1.00, -0.06],
                    showlegend =True,
                    )
                if fig_meta is not None:
                    figs_meta.append(fig_meta)
                
            # Cleanup
            
            if 'colors' in locals(): del colors
            if 'df_dive' in locals(): del df_dive
            if 'df_position' in locals(): del df_position
            if 'df_profiles' in locals(): del df_profiles
            if 'dive' in locals(): del dive
            if 'dt_str' in locals(): del dt_str
            if 'fig' in locals(): del fig
            if 'fig_meta' in locals(): del fig_meta
            if 'figs' in locals(): del figs
            if 'i' in locals(): del i
            if 'rng' in locals(): del rng
            gc.collect()
            
        except Exception as exc:
            errstr = 'Failed to generate profile plots for float {}'.format(float_id)
            if hasattr(args, 'halt') and args.halt:
                raise Exception(errstr)
            logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
    
    return figs_meta


def WriteContourPlots(float_id, float_aggregate_data, dpath_float, dives, max_dive):
    """Write the aggregate profile contour plots for one float; return their figure metadata.

    Takes the shared plot-group parameters (float_id, float_aggregate_data, dpath_float, dives,
    max_dive) and uses float_id, float_aggregate_data, dpath_float and dives.

    Regrids the 'profile' data (with 'profile_position' for the profile times) and plots it as
    profile_contour_temp, profile_contour_saln, profile_contour_dens and profile_contour_sigma0
    (category 'profile_contour').

    Returns the list of figure metadata dicts from WritePlotImageFiles, empty if there is no
    'profile' data. A failure is logged and swallowed unless --halt-on-error (-H) is given.
    """
    
    figs_meta = []
    
    if not 'profile' in float_aggregate_data or len(float_aggregate_data['profile']) < 1:
        logger.warning('No profile data for float {}'.format(float_id))
    else:
        
        PCUTOFF = 500
        
        try: 
        
            # Preprocess profile data
            
            df_profiles = float_aggregate_data['profile']
            df_profile_positions = float_aggregate_data['profile_position']
            
            df_profiles.loc[
                (df_profiles['pres'] <= -5 )|(df_profiles['pres'] >= 3000)|df_profiles['pres'].isna(),
                ['pres','dens','sigma0']] = np.nan
            df_profiles.loc[
                (df_profiles['saln'] <= 20 )|(df_profiles['saln'] >= 40)|df_profiles['saln'].isna(),
                ['saln','dens','sigma0']] = np.nan
            df_profiles.loc[
                (df_profiles['temp'] <= -5 )|(df_profiles['temp'] >= 40)|df_profiles['temp'].isna(),
                ['temp','dens','sigma0']] = np.nan
            
            
            
            df_profiles = df_profiles[~df_profiles['pres'].isna()]
            
            df_profiles = df_profiles[df_profiles['dive'] >= 0]   # dive 0 (diagnostic) included
            df_profile_positions = df_profile_positions[df_profile_positions['dive'] >= 0]
            
            df_profiles = df_profiles.drop_duplicates(subset=['dive','pres'], ignore_index=True)
            if len(df_profiles) < 1 or len(df_profile_positions) < 1:
                logger.warning('No usable profile data for contour plots of float {}'.format(float_id))
                return figs_meta
            
            # Calculate data ranges
            
            rng = dict(
                dens   = np.array([]),
                pres   = np.array([ np.round(np.percentile(df_profiles['pres'].values, [90])[0]+5, -1), 2 ]).astype(np.double),
                saln   = np.array([]),
                sigma0 = np.array([]),
                temp   = np.array([]),
                time   = np.array([]),
                )

            if rng['pres'][0] > PCUTOFF:
                rng['pres'][0] = PCUTOFF
                
            df_profiles.loc[ (df_profiles['pres'] > (rng['pres'][0] + 5))|(df_profiles['pres'] < (rng['pres'][1]-1)), ['pres','saln', 'temp','dens','sigma0'] ] = np.nan
            df_profiles = df_profiles[~df_profiles['pres'].isna()]
            
            # if rng['pres'][0] > 1000:
                # rng['pres'][0] = 1000
            
            
            # df_profiles = df_profiles[df_profiles['pres']<rng['pres'][0]]
            
            rng['dens'] = RangePercentile(df_profiles['dens'].values, [1, 99])
            rng['dens'] = np.round(rng['dens'] + [ -0.05, 0.05 ], 1)
            
            rng['saln'] = RangePercentile(df_profiles['saln'].values, [5, 98])
            rng['saln'] = np.round(rng['saln'] + [ -0.55, 0.15 ], 1)

            rng['sigma0'] = RangePercentile(df_profiles['sigma0'].values, [1, 99])
            rng['sigma0'] = np.round(rng['sigma0'] + [ -0.05, 0.05 ], 1)

            rng['temp'] = RangePercentile(df_profiles['temp'].values, [1, 99])
            rng['temp'] = np.round(rng['temp'] + [ -1.25, 1.25 ], 1)
            
            rng['time'] = np.array([
                df_profile_positions.iloc[0]['dt_epoch'],
                df_profile_positions.iloc[-1]['dt_epoch']
                ])
            
            rng['time'] = np.round(rng['time'] + [(rng['time'][1] - rng['time'][0]) * -0.01, (rng['time'][1] - rng['time'][0]) * +0.01] + [-3600, +3600])
            rng['time'] = [ DateTime().dt_from_epoch(x).dt_str for x in rng['time'] ]     
            
            # Generate pressure (y-axis) grid
            
            grid_pres = np.array([])
            
            if rng['pres'][0] <= 100:
                
                grid_pres = np.array([ x for x in range(int(rng['pres'][1]), int(rng['pres'][0])+1, 1) ])
                
            elif rng['pres'][0] <= 300:
                
                grid_pres = np.array([ x for x in range(int(rng['pres'][1]), 100, 1) ])
                grid_pres = np.concatenate(
                    (grid_pres, np.array([ x for x in range(100, int(rng['pres'][0])+2, 2) ])))
                
            # elif rng['pres'][0] <= 1000:
            else:
                
                grid_pres = np.array([ x for x in range(int(rng['pres'][1]), 100, 1) ])
                grid_pres = np.concatenate(
                    (grid_pres, np.array([ x for x in range(100, 300, 2) ])))
                grid_pres = np.concatenate(
                    (grid_pres, np.array([ x for x in range(300, int(rng['pres'][0])+5, 5) ])))
            
            # else:
                
                # grid_pres = np.array([ x for x in range(int(rng['pres'][1]), 100, 2) ])
                # grid_pres = np.concatenate(
                    # (grid_pres, np.array([ x for x in range(100, 300, 5) ])))
                # grid_pres = np.concatenate(
                    # (grid_pres, np.array([ x for x in range(300, int(rng['pres'][0]), 20) ])))
                
            # Initialize grids
            
            grid_time = np.array([])
                
            regrid_dive   = np.array([]).reshape(0,len(grid_pres))
            regrid_dens   = np.array([]).reshape(0,len(grid_pres))
            regrid_saln   = np.array([]).reshape(0,len(grid_pres))
            regrid_sigma0 = np.array([]).reshape(0,len(grid_pres))
            regrid_temp   = np.array([]).reshape(0,len(grid_pres))

            # Regrid data
            
            for dive_num in dives:
                
                # Check dive data
                
                if(dive_num < 1):
                    continue
                
                df_profile_pos = df_profile_positions[df_profile_positions['dive'] == dive_num]
                
                if len(df_profile_pos) < 1:
                    continue
                
                df_profile = df_profiles[df_profiles['dive'] == dive_num]
                
                if len(df_profile) < 1:
                    continue
                
                if len(df_profile[~df_profile['pres'].isna()]) < 4:
                    logger.debug('Fewer than 4 profile samples for float {}, dive {}; left out of the contours'.format(float_id, dive_num))
                    continue
                
                # Interpolate data
                
                df_profile = df_profile.sort_values('pres', ignore_index=True)
                
                grid_time = np.append(grid_time, df_profile_pos['dt_str'].values[0])
                
                profile_regrid_dens = interpolate.interp1d(
                    df_profile['pres'].values, 
                    df_profile['dens'].values, 
                    kind='linear', 
                    bounds_error=False)(grid_pres)
                profile_regrid_saln = interpolate.interp1d(
                    df_profile['pres'].values, 
                    df_profile['saln'].values, 
                    kind='linear', 
                    bounds_error=False)(grid_pres)
                profile_regrid_sigma0 = interpolate.interp1d(
                    df_profile['pres'].values, 
                    df_profile['sigma0'].values, 
                    kind='linear', 
                    bounds_error=False)(grid_pres)
                profile_regrid_temp = interpolate.interp1d(
                    df_profile['pres'].values, 
                    df_profile['temp'].values, 
                    kind='linear', 
                    bounds_error=False)(grid_pres)
                
                regrid_dive = np.vstack([regrid_dive, np.array([dive_num] * len(grid_pres))])
                regrid_dens = np.vstack([regrid_dens, profile_regrid_dens])
                regrid_saln = np.vstack([regrid_saln, profile_regrid_saln])
                regrid_sigma0 = np.vstack([regrid_sigma0, profile_regrid_sigma0])
                regrid_temp = np.vstack([regrid_temp, profile_regrid_temp])
         
            if len(grid_time) < 2:
                logger.warning('Fewer than 2 usable profiles for contour plots of float {}'.format(float_id))
                return figs_meta

            # Reshape regridded data
            
            regrid_dive = np.transpose(regrid_dive)
            regrid_dens = np.transpose(regrid_dens).astype(np.double)
            regrid_dens = np.ndarray.round(regrid_dens, 2)
            regrid_saln = np.transpose(regrid_saln).astype(np.double)
            regrid_saln = np.ndarray.round(regrid_saln, 2)
            regrid_sigma0 = np.transpose(regrid_sigma0).astype(np.double)
            regrid_sigma0 = np.ndarray.round(regrid_sigma0, 2)
            regrid_temp = np.transpose(regrid_temp).astype(np.double)
            regrid_temp = np.ndarray.round(regrid_temp, 2)
            
            # custom data 
            
            customdata=np.stack(
                (   [ [ '{:.0f}'.format(y) if ~np.isnan(y) else '-' for y in x ] for x in regrid_dive ], 
                    [ [ '{:.2f}'.format(y) if ~np.isnan(y) else '-' for y in x ] for x in regrid_temp ] , 
                    [ [ '{:.2f}'.format(y) if ~np.isnan(y) else '-' for y in x ] for x in regrid_saln ] , 
                    [ [ '{:.2f}'.format(y) if ~np.isnan(y) else '-' for y in x ] for x in regrid_sigma0 ]
                ), 
                -1)
                
            # adjust range:
            deep = rng['pres'][0] > 300           # size class from the axis before the 2% margin
            rng['pres'] = [ rng['pres'][0] * 1.02, 0 ]
           
            
            # Generate figures
            
            figs=dict(
                profile_contour_dens = go.Figure(
                    data = go.Contour(
                        x=grid_time,
                        y=grid_pres,
                        z=regrid_dens,
                        zauto=False,
                        zmin=rng['dens'][0],
                        zmax=rng['dens'][1],
                        connectgaps=False,
                        contours=dict(
                            coloring ='heatmap',
                            showlabels = False, 
                            labelfont = dict( 
                                size = 10,
                                color = 'white',
                            )
                        ),
                        colorbar=dict(
                            title=dict(
                                text='In-situ Density Anomaly, ρ - 1000 [kg m<sup>−3</sup>]',
                                side='top'
                                ), 
                            #side='top',
                            thickness=20,
                            orientation='h',
                        ),
                        colorscale='dense',
                        customdata=np.stack(
                            (   [ [ '{:.0f}'.format(y) if ~np.isnan(y) else '-' for y in x ] for x in regrid_dive ], 
                                [ [ '{:.2f}'.format(y) if ~np.isnan(y) else '-' for y in x ] for x in regrid_dens ], 
                                [ [ '{:.2f}'.format(y) if ~np.isnan(y) else '-' for y in x ] for x in regrid_temp ] , 
                                [ [ '{:.2f}'.format(y) if ~np.isnan(y) else '-' for y in x ] for x in regrid_saln ] , 
                                [ [ '{:.2f}'.format(y) if ~np.isnan(y) else '-' for y in x ] for x in regrid_sigma0 ]
                            ), 
                            -1),
                        hovertemplate='<br>'.join([
                            'Dive <b>%{customdata[0]}</b>: Profile',
                            '%{x|%Y-%m-%d %H:%M}Z',
                            'p = %{y:.0f} dBar',
                            'S = %{customdata[3]} PSU',
                            'T = %{customdata[2]} °C',
                            'ρ − 1000 = %{customdata[1]} kg m<sup>−3</sup>',
                            'σ<sub>Θ</sub> = %{customdata[4]} kg m<sup>−3</sup>',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color='rgba(0,0,0,0.5)',
                            smoothing=0.85,
                            width=0.3,
                            ),
                    ),
                    layout=dict(
                        title = dict(text='{}: In-situ Density Contour'.format(float_id)),
                        xaxis=dict(
                            title='',
                            autorange=False,
                            range=rng['time'],
                        ),
                        yaxis=dict(
                            title='Pressure [dBar]',
                            autorange=False,
                            range=rng['pres'],
                        ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                    )
                ),
                profile_contour_saln = go.Figure(
                    data = go.Contour(
                        x=grid_time,
                        y=grid_pres,
                        z=regrid_saln,
                        zauto=False,
                        zmin=rng['saln'][0],
                        zmax=rng['saln'][1],
                        connectgaps=False,
                        contours=dict(
                            coloring ='heatmap',
                            showlabels = False, 
                            labelfont = dict( 
                                size = 10,
                                color = 'white',
                            ),
                        ),
                        colorbar=dict(
                            title=dict(
                                text='Salinity [PSU]',
                                side='top'
                                ), 
                            #side='top',
                            thickness=20,
                            orientation='h',
                        ),
                        colorscale='haline',
                        customdata=customdata,
                        hovertemplate='<br>'.join([
                            'Dive <b>%{customdata[0]}</b>: Profile',
                            '%{x|%Y-%m-%d %H:%M}Z',
                            'p = %{y:.0f} dBar',
                            'S = %{customdata[2]} PSU',
                            'T = %{customdata[1]} °C',
                            'σ<sub>Θ</sub> = %{customdata[3]} kg m<sup>−3</sup>',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color='rgba(0,0,0,0.5)',
                            smoothing=0.85,
                            width=0.3,
                            ),
                    ),
                    layout=dict(
                        title = dict(text='{}: Salinity Contour'.format(float_id)),
                        xaxis=dict(
                            title='',
                            autorange=False,
                            range=rng['time'],
                        ),
                        yaxis=dict(
                            title='Pressure [dBar]',
                            autorange=False,
                            range=rng['pres'],
                        ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                    )
                ),
                profile_contour_sigma0 = go.Figure(
                    data = go.Contour(
                        x=grid_time,
                        y=grid_pres,
                        z=regrid_sigma0,
                        zauto=False,
                        zmin=rng['sigma0'][0],
                        zmax=rng['sigma0'][1],
                        connectgaps=False,
                        contours=dict(
                            coloring ='heatmap',
                            showlabels = False, 
                            labelfont = dict( 
                                size = 10,
                                color = 'white',
                            )
                        ),
                        colorbar=dict(
                            title=dict(
                                text='Potential Density Anomaly, σ<sub>Θ</sub> [kg m<sup>−3</sup>]',
                                side='top'
                                ), 
                            #side='top',
                            thickness=20,
                            orientation='h',
                        ),
                        colorscale='dense',
                        customdata=customdata,
                        hovertemplate='<br>'.join([
                            'Dive <b>%{customdata[0]}</b>: Profile',
                            '%{x|%Y-%m-%d %H:%M}Z',
                            'p = %{y:.0f} dBar',
                            'S = %{customdata[2]} PSU',
                            'T = %{customdata[1]} °C',
                            'σ<sub>Θ</sub> = %{customdata[3]} kg m<sup>−3</sup>',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color='rgba(0,0,0,0.5)',
                            smoothing=0.85,
                            width=0.3,
                            ),
                    ),
                    layout=dict(
                        title = dict(text='{}: Potential Density Contour'.format(float_id)),
                        xaxis=dict(
                            title='',
                            autorange=False,
                            range=rng['time'],
                        ),
                        yaxis=dict(
                            title='Pressure [dBar]',
                            autorange=False,
                            range=rng['pres'],
                        ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                    )
                ),
                profile_contour_temp = go.Figure(
                    data = go.Contour(
                        x=grid_time,
                        y=grid_pres,
                        z=regrid_temp,
                        zauto=False,
                        zmin=rng['temp'][0],
                        zmax=rng['temp'][1],
                        connectgaps=False,
                        contours=dict(
                            coloring ='heatmap',
                            showlabels = False, 
                            labelfont = dict( 
                                size = 10,
                                color = 'white',
                            )
                        ),
                        colorbar=dict(
                            title=dict(
                                text='Temperature [°C]',
                                side='top'
                                ), 
                            #side='top',
                            thickness=20,
                            orientation='h',
                        ),
                        colorscale='thermal',
                        customdata=customdata,
                        hovertemplate='<br>'.join([
                            'Dive <b>%{customdata[0]}</b>: Profile',
                            '%{x|%Y-%m-%d %H:%M}Z',
                            'p = %{y:.0f} dBar',
                            'S = %{customdata[2]} PSU',
                            'T = %{customdata[1]} °C',
                            'σ<sub>Θ</sub> = %{customdata[3]} kg m<sup>−3</sup>',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color='rgba(0,0,0,0.5)',
                            smoothing=0.85,
                            width=0.3,
                            ),
                    ),
                    layout=dict(
                        title = dict(text='{}: Temperature Contour'.format(float_id)),
                        xaxis=dict(
                            title='',
                            autorange=False,
                            range=rng['time'],
                        ),
                        yaxis=dict(
                            title='Pressure [dBar]',
                            autorange=False,
                            range=rng['pres'],
                        ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                    )
                ),
            )
                
            # Write plot files
            
            if not np.isfinite(rng['saln']).all():
                DropFigures(figs, ['profile_contour_saln', 'profile_contour_dens', 'profile_contour_sigma0'], 'No salinity', float_id)

            # Each contour only over the profiles with data for its variable: plotly.js fails to
            # render a contour whose columns are mostly empty (Error 525; 9296, whose salinity is
            # missing on 625 of 711 profiles, 2026-11-20), and the empty profiles add nothing.
            for fig in list(figs.keys()):
                trace = figs[fig].data[0]
                z = np.asarray(trace.z, dtype=np.double)
                keep = np.isfinite(z).any(axis=0)
                if keep.all():
                    continue
                if keep.sum() < 2:
                    DropFigures(figs, [fig], 'Fewer than 2 profiles with data', float_id)
                    continue
                logger.debug('{} of float {}: {} of {} profiles without data left out'.format(
                    fig, float_id, int((~keep).sum()), len(keep)))
                trace.update(x = np.asarray(grid_time)[keep], z = z[:, keep],
                             customdata = np.asarray(trace.customdata)[:, keep])
            for fig in list(figs.keys()):
                
                fig_meta = WritePlotImageFiles(
                    id_str = fig, 
                    figure = figs[fig], 
                    float_id = float_id,
                    dpath_float = dpath_float,
                    category = 'profile_contour',
                    # wide = True,
                    size = 'figWideXL' if deep else 'figWideL',
                    ts_pos = [1.00, -0.06],
                    showlegend = False,
                    )
                if fig_meta is not None:
                    figs_meta.append(fig_meta)
                
            # Cleanup
            
            if 'customdata' in locals(): del customdata
            if 'df_profile' in locals(): del df_profile
            if 'df_profile_pos' in locals(): del df_profile_pos
            if 'df_profiles' in locals(): del df_profiles
            if 'dive_num' in locals(): del dive_num
            if 'fig' in locals(): del fig
            if 'fig_meta' in locals(): del fig_meta
            if 'figs' in locals(): del figs
            if 'grid_pres' in locals(): del grid_pres
            if 'grid_time' in locals(): del grid_time
            if 'profile_regrid_dens' in locals(): del profile_regrid_dens
            if 'profile_regrid_saln' in locals(): del profile_regrid_saln
            if 'profile_regrid_sigma0' in locals(): del profile_regrid_sigma0
            if 'profile_regrid_temp' in locals(): del profile_regrid_temp
            if 'regrid_dens' in locals(): del regrid_dens
            if 'regrid_dive' in locals(): del regrid_dive
            if 'regrid_saln' in locals(): del regrid_saln
            if 'regrid_sigma0' in locals(): del regrid_sigma0
            if 'regrid_temp' in locals(): del regrid_temp
            if 'rng' in locals(): del rng
            gc.collect()
            
        except Exception as exc:
            
            errmsg = 'Failed to generate profile contour plots for float {}'.format(float_id)
            if hasattr(args, 'halt') and args.halt:
                raise Exception(errmsg)
            else:
                logger.error('{} ({}: {})'.format(errmsg, type(exc).__name__, exc))
    
    return figs_meta


def WriteAscentPlots(float_id, float_aggregate_data, dpath_float, dives, max_dive):
    """Write the aggregate ascent plots for one float; return their figure metadata.

    Takes the shared plot-group parameters (float_id, float_aggregate_data, dpath_float, dives,
    max_dive) and uses float_id, float_aggregate_data, dpath_float and dives.

    Plots the 'ascent' data as ascent, ascent_rate_v_pres, ascent_rate_v_time, ascent_rate_avg and
    ascent_sample_count (category 'ascent').

    Returns the list of figure metadata dicts from WritePlotImageFiles, empty if there is no
    'ascent' data. A failure is logged and swallowed unless --halt-on-error (-H) is given.
    """
    
    figs_meta = []
    
    if not 'ascent' in float_aggregate_data or len(float_aggregate_data['ascent']) < 1:
        logger.warning('No ascent data for float {}'.format(float_id))
    else:
        try: 
            
            # Create color range
            
            #colors = list(Color("#3333FF").range_to(Color("#FF3333"), len(dives)))
            #colors = [ 'rgb'+str(tuple([round(255*y) for y in x.rgb])) for x in colors]
            colors = [colorsys.hsv_to_rgb(x*.666/((len(dives)-1) or 1),.8,1) for x in range(len(dives))][::-1]
            colors = ['rgb'+str(tuple([round(255*y/5)*5 for y in x])) for x in colors]
            colors[len(dives)-1] = 'rgb(0,0,0)'
            
            # Preprocess Data
            
            df_dives = float_aggregate_data['ascent']
            df_dives = df_dives[~df_dives['pres'].isna()]
            df_dives = df_dives[~df_dives['dt_ref_delta_sec'].isna()]

            
            
            if len(df_dives) < 1:
                logger.warning('No usable ascent data for float {}'.format(float_id))
                return figs_meta

            df_dives_gb =  df_dives[df_dives['phase_code'] == 13][["dive","pres","rate"]].groupby(['dive'])
            df_dives_gb_min = df_dives_gb.min()
            df_dives_gb_max = df_dives_gb.max()
            df_dives_gb_mean = df_dives_gb.mean()
            df_dives_gb_std = df_dives_gb.std()
            
            # Calculate data ranges
            
            rng = dict(
                dt_ref_delta_min = np.array([0, np.max(df_dives['dt_ref_delta_sec'].values)/60]).astype(np.double),
                pres             = np.array([np.max(df_dives['pres'].values), 0]).astype(np.double),
                rate             = RangePercentile(df_dives['rate'].values, [1, 99]),
                dive             = np.array([0, np.max(df_dives['dive'].values)]).astype(np.double),
                )
            rng['dt_ref_delta_min'] = np.round(rng['dt_ref_delta_min']   + [ 0.00, 1.00], 0)
            rng['pres']             = np.round(rng['pres']   + [ 10.00, 0.00], 0)
            rng['rate']             = np.round(rng['rate']   + [-9.00, 9.00], 0)
            rng['dive']             = rng['dive']   + [-0.50, 0.50]
            if rng['rate'][0] > -2: 
                rng['rate'][0] = -2
            
            # Generate figures
            
            figs = dict(
                ascent = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Ascent'.format(float_id)),
                        xaxis=dict(
                            title='Time [minutes]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['dt_ref_delta_min'],
                            ),
                        yaxis=dict(
                            title='Pressure [dBar]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['pres'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                ascent_rate_v_pres = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Ascent Rate'.format(float_id)),
                        xaxis=dict(
                            title='Vertical Rate [mBar s<sup>−1</sup>]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['rate'],
                            ),
                        yaxis=dict(
                            title='Pressure [dBar]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['pres'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                ascent_rate_v_time = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Ascent Rate'.format(float_id)),
                        xaxis=dict(
                            title='Time [minutes]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['dt_ref_delta_min'],
                            ),
                        yaxis=dict(
                            title='Vertical Rate [mBar s<sup>−1</sup>]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['rate'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                ascent_rate_avg = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Average Ascent Rate'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['dive'],
                            ),
                        yaxis=dict(
                            title='Vertical Rate [mBar s<sup>−1</sup>]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['rate'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        legend=dict(
                            # title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),                            
                ascent_sample_count = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: No. Ascent Samples'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            autorange=False,
                            range=rng['dive']
                            ),
                        yaxis=dict(
                            title='Samples',
                            # ticklabelposition='inside',
                            # autorange=False,
                            # range=rng['temp'],
                            ),
                        bargap=0,
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        # legend=dict(
                            # title='Dive',
                            # font=dict(size=10)
                            # ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                )
            
            # Add traces to figures
            
            figs['ascent_rate_v_pres'].add_trace(go.Scatter(
                x=[0, 0],
                y=[0, rng['pres'][0]],
                hoverinfo='none',
                line=dict(
                    color='rgb(222, 222, 222)',
                    dash='dash',
                    width=1.5,
                ),
                mode = 'lines',
                showlegend=False,
                ))
            figs['ascent_rate_v_time'].add_trace(go.Scatter(
                x=[0, rng['dt_ref_delta_min'][1]],
                y=[0, 0],
                hoverinfo='none',
                line=dict(
                    color='rgb(222, 222, 222)',
                    dash='dash',
                    width=1.5,
                ),
                mode = 'lines',
                showlegend=False,
                ))
            figs['ascent_rate_avg'].add_trace(go.Scatter(
                x=[rng['dive'][0], rng['dive'][1]] ,
                y=[0, 0],
                hoverinfo='none',
                line=dict(
                    color='rgb(222, 222, 222)',
                    dash='dash',
                    width=1.5,
                ),
                mode = 'lines',
                showlegend=False,
                ))
            
            i=0
            for dive in dives:
                try: 
            
                    df_dive = df_dives[df_dives['dive'] == dive]
                    
                    if len(df_dive) < 1:
                        logger.debug('No ascent data for float {}, dive {}'.format(float_id, dive))
                        i=i+1
                        continue

                    if len(df_dive) == 1:
                        logger.warning('Only one ascent point for float {}, dive {}'.format(float_id, dive))
                        i=i+1
                        continue

                    figs['ascent'].add_trace(go.Scatter(
                        x=np.round(df_dive['dt_ref_delta_sec'].astype(np.double)/60,2),
                        y=df_dive['pres'],
                        customdata=np.stack((df_dive['dt_str'], [ '-' if np.isnan(x) else '{:.2f}'.format(x) for x in df_dive['rate'].astype(np.double)]), -1),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>: Ascent'.format(dive),
                            '%{customdata[0]|%Y-%m-%d %H:%M:%S}Z',
                            'Δt = %{x:.1f} min',
                            'p = %{y:.1f} dBar',
                            'dp/dt = %{customdata[1]} mBar s<sup>−1</sup>',
                            '<extra></extra>',
                            ]),                               
                        line=dict(
                            color=colors[i],
                            width=2 if dive == dives[-1] else 1.2,
                            ),
                        name='{}'.format(dive),
                        mode='lines'
                        ))
                    figs['ascent_rate_v_pres'].add_trace(go.Scatter(
                        x=df_dive['rate'],
                        y=df_dive['pres'],
                        customdata=df_dive['dt_str'],
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>: Ascent'.format(dive),
                            '%{customdata|%Y-%m-%d %H:%M:%S}Z',
                            'p = %{y:.1f} dBar',
                            'dp/dt = %{x:.2f} mBar s<sup>−1</sup>',
                            '<extra></extra>',
                            ]),                               
                        line=dict(
                            color=colors[i],
                            width=2 if dive == dives[-1] else 1.2,
                            ),
                        name='{}'.format(dive),
                        mode='lines'
                        ))
                    figs['ascent_rate_v_time'].add_trace(go.Scatter(
                        x=np.round(df_dive['dt_ref_delta_sec'].astype(np.double)/60,2),
                        y=df_dive['rate'],
                        customdata=np.stack((df_dive['dt_str'], df_dive['pres']), -1),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>: Ascent'.format(dive),
                            '%{customdata[0]|%Y-%m-%d %H:%M:%S}Z',
                            'Δt = %{x:.1f} min',
                            'p = %{customdata[1]:.1f} dBar',
                            'dp/dt = %{y:.2f} mBar s<sup>−1</sup>',
                            '<extra></extra>',
                            ]),                               
                        line=dict(
                            color=colors[i],
                            width=2 if dive == dives[-1] else 1.2,
                            ),
                        name='{}'.format(dive),
                        mode='lines'
                        ))
                except Exception as exc:
                    errstr = 'Failed to add traces to ascent plots for float {}, dive {}'.format(float_id, dive)
                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                i=i+1
                
            # Add traces to average figures
               
            pre = 'ascent_'   
            for x in [ 
                    ('rate', 
                    '<br>'.join([
                        'Dive <b>%{x}</b>: Ascent',
                        'min = %{customdata[0]:.1f} mBar s<sup>−1</sup>',
                        'mean = %{y:.2f} mBar s<sup>−1</sup>',
                        'max = %{customdata[1]:.1f} mBar s<sup>−1</sup>',
                        'σ = %{customdata[2]:.2f} mBar s<sup>−1</sup>',
                        '<extra></extra>',
                        ]),
                    ) ]:
                var = x[0]
                dive, min, mean, max, std = df_dives_gb_mean.index.values, df_dives_gb_min[var], df_dives_gb_mean[var], df_dives_gb_max[var], df_dives_gb_std[var]
                hovertemplate = x[1]
                
                figs[pre+var+'_avg'].add_trace(go.Scatter(
                    x = np.vstack((dive, dive, [np.nan]*len(dive))).flatten('F'),
                    y = np.vstack((min, max, [np.nan]*len(dive))).flatten('F'),
                    hoverinfo='none',
                    line=dict(
                        color='rgb(194,204,204)',
                        width=1.5,
                        ),
                    mode='lines',
                    name='min./max.'
                    )) 
                figs[pre+var+'_avg'].add_trace(go.Scatter(
                    x = np.vstack((dive, dive, [np.nan]*len(dive))).flatten('F'),
                    y = np.vstack((np.maximum(mean - std, min), np.minimum(mean + std, max), [np.nan]*len(dive))).flatten('F'),
                    hoverinfo='none',
                    line=dict(
                        color='rgb(123,123,123)',
                        width=1.5,
                        ),                                
                    mode='lines',
                    name='±1σ',
                    ))   
                figs[pre+var+'_avg'].add_trace(go.Scatter(
                    x=dive,
                    y=mean,
                    customdata=np.stack((min, max, std), -1),
                    hovertemplate=hovertemplate,
                    line=dict(
                        color='rgb(0,0,0)',
                        width=1.2,
                        ), 
                    mode='lines',
                    name='mean',
                    ))
                    
            figs['ascent_sample_count'].add_trace(go.Bar(
                x=df_dives_gb.count().index.values,
                y=np.round((df_dives_gb.count()['pres'].values + 1) / 2),
                hovertemplate='<br>'.join([
                    'Dive <b>%{x}</b>: Ascent',
                    '%{y:.0f} samples',
                    '<extra></extra>',
                    ]),
                marker=dict(
                    color='rgb(220,220,220)',
                    line=dict(
                        color='rgb(188, 188, 188)',
                        width=0.5,
                        ),
                    ),
                showlegend=False,
                ))                               
                
            # Write plot files    
            
            fig_size = dict(
                ascent_rate_avg = 'fig2',
                ascent_sample_count = 'figWideXS',
                )
            
            for fig in figs.keys():
                
                fig_meta = WritePlotImageFiles(
                    id_str = fig, 
                    figure = figs[fig], 
                    float_id = float_id,
                    dpath_float = dpath_float,
                    category = 'ascent',
                    # wide = False,
                    size = fig_size[fig] if fig in fig_size.keys() else 'fig',
                    ts_pos = [1.00, -0.06],
                    showlegend = True,
                    )
                if fig_meta is not None:
                    figs_meta.append(fig_meta)
                    
            # Cleanup
            
            if 'colors' in locals(): del colors
            if 'df_dive' in locals(): del df_dive
            if 'df_dives' in locals(): del df_dives
            if 'df_dives_gb' in locals(): del df_dives_gb
            if 'dive' in locals(): del dive
            if 'fig' in locals(): del fig
            if 'fig_meta' in locals(): del fig_meta
            if 'figs' in locals(): del figs
            if 'i' in locals(): del i
            if 'rng' in locals(): del rng
            gc.collect()                
          
        except Exception as exc:
            errstr = 'Failed to generate ascent plots for float {}'.format(float_id)
            if hasattr(args, 'halt') and args.halt:
                raise Exception(errstr)
            logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
    
    return figs_meta


def WriteDescentPlots(float_id, float_aggregate_data, dpath_float, dives, max_dive):
    """Write the aggregate descent plots for one float; return their figure metadata.

    Takes the shared plot-group parameters (float_id, float_aggregate_data, dpath_float, dives,
    max_dive) and uses float_id, float_aggregate_data, dpath_float and dives.

    Plots the 'descent' data as descent, descent_rate_v_pres, descent_rate_v_time, descent_rate_avg
    and descent_sample_count (category 'descent').

    Returns the list of figure metadata dicts from WritePlotImageFiles, empty if there is no
    'descent' data. A failure is logged and swallowed unless --halt-on-error (-H) is given.
    """
    
    figs_meta = []
    
    if not 'descent' in float_aggregate_data or len(float_aggregate_data['descent']) < 1:
        logger.warning('No descent data for float {}'.format(float_id))
    else:
    
        try: 
        
            # Create color range
            
            #colors = list(Color("#3333FF").range_to(Color("#FF3333"), len(dives)))
            #colors = [ 'rgb'+str(tuple([round(255*y) for y in x.rgb])) for x in colors]
            colors = [colorsys.hsv_to_rgb(x*.666/((len(dives)-1) or 1),.8,1) for x in range(len(dives))][::-1]
            colors = ['rgb'+str(tuple([round(255*y/5)*5 for y in x])) for x in colors]
            colors[len(dives)-1] = 'rgb(0,0,0)'
            
            # Preprocess Data
            
            df_dives = float_aggregate_data['descent']
            df_dives = df_dives[~df_dives['pres'].isna()]
            df_dives = df_dives[~df_dives['dt_ref_delta_sec'].isna()]
            
            if len(df_dives) < 1:
                logger.warning('No usable descent data for float {}'.format(float_id))
                return figs_meta

            df_dives_gb = df_dives[["dive","pres","rate"]].groupby(['dive'])
            df_dives_gb_min = df_dives_gb.min()
            df_dives_gb_max = df_dives_gb.max()
            df_dives_gb_mean = df_dives_gb.mean()
            df_dives_gb_std = df_dives_gb.std()
            
            # Calculate data ranges
            
            rng = dict(
                dt_ref_delta_min = np.array([0, np.max(df_dives['dt_ref_delta_sec'].values)/60]).astype(np.double),
                pres             = np.array([np.max(df_dives['pres'].values), 0]).astype(np.double),
                rate             = RangePercentile(df_dives['rate'].values, [1, 99]),
                dive             = np.array([0, np.max(df_dives['dive'].values)]).astype(np.double),
                )
            rng['dt_ref_delta_min'] = np.round(rng['dt_ref_delta_min']   + [ 0.00, 1.00], 0)
            rng['pres']             = np.round(rng['pres']   + [ 1.00, 0.00], 0)
            rng['rate']             = np.round(rng['rate']   + [-9.00, 9.00], 0)
            rng['dive']             = rng['dive']   + [-0.50, 0.50]
            
            if rng['rate'][1] < 2: 
                rng['rate'][1] = 2
            
            # Generate figures 
            
            figs = dict(
                descent = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Descent'.format(float_id)),
                        xaxis=dict(
                            title='Time [minutes]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['dt_ref_delta_min'],
                            ),
                        yaxis=dict(
                            title='Pressure [dBar]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['pres']
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                descent_rate_v_pres = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Descent Rate'.format(float_id)),
                        xaxis=dict(
                            title='Vertical Rate [mBar s<sup>−1</sup>]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['rate'],
                            ),
                        yaxis=dict(
                            title='Pressure [dBar]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['pres'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                descent_rate_v_time = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Descent Rate'.format(float_id)),
                        xaxis=dict(
                            title='Time [minutes]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['dt_ref_delta_min'],
                            ),
                        yaxis=dict(
                            title='Vertical Rate [mBar s<sup>−1</sup>]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['rate'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                descent_rate_avg = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Average Descent Rate'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['dive'],
                            ),
                        yaxis=dict(
                            title='Vertical Rate [mBar s<sup>−1</sup>]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['rate'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        legend=dict(
                            # title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                descent_sample_count = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: No. Descent Samples'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            autorange=False,
                            range=rng['dive']
                            ),
                        yaxis=dict(
                            title='Samples',
                            # ticklabelposition='inside',
                            # autorange=False,
                            # range=rng['temp'],
                            ),
                        bargap=0,
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),                        
                )
            
            # Add traces to figures
            
            figs['descent_rate_v_pres'].add_trace(go.Scatter(
                x=[0, 0],
                y=[0, rng['pres'][0]],
                hoverinfo='none',
                line=dict(
                    color='rgb(222, 222, 222)',
                    dash='dash',
                    width=1.5,
                ),
                mode = 'lines',
                showlegend=False,
                ))
            figs['descent_rate_v_time'].add_trace(go.Scatter(
                x=[0, rng['dt_ref_delta_min'][1]],
                y=[0, 0],
                hoverinfo='none',
                line=dict(
                    color='rgb(222, 222, 222)',
                    dash='dash',
                    width=1.5,
                ),
                mode = 'lines',
                showlegend=False,
                ))
            figs['descent_rate_avg'].add_trace(go.Scatter(
                x=[rng['dive'][0], rng['dive'][1]],
                y=[0, 0],
                hoverinfo='none',
                line=dict(
                    color='rgb(222, 222, 222)',
                    dash='dash',
                    width=1.5,
                ),
                mode = 'lines',
                showlegend=False,
                ))
            
            i=0
            for dive in dives:
            
                try: 
                    df_dive = df_dives[df_dives['dive'] == dive]

                    if len(df_dive) < 1:
                        logger.debug('No descent data for float {}, dive {}'.format(float_id, dive))
                        i=i+1
                        continue

                    if len(df_dive) == 1:
                        logger.warning('Only one descent point for float {}, dive {}'.format(float_id, dive))
                        i=i+1
                        continue
                    
                    figs['descent'].add_trace(go.Scatter(
                        x=np.round(df_dive['dt_ref_delta_sec'].astype(np.double)/60,2),
                        y=df_dive['pres'],
                        customdata=np.stack((df_dive['dt_str'], [ '-' if np.isnan(x) else '{:.2f}'.format(x) for x in df_dive['rate'].astype(np.double)]), -1),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>: Descent'.format(dive),
                            '%{customdata[0]|%Y-%m-%d %H:%M:%S}Z',
                            'Δt = %{x:.1f} min',
                            'p = %{y:.1f} dBar',
                            'dp/dt = %{customdata[1]} mBar s<sup>−1</sup>',
                            '<extra></extra>',
                            ]),                                
                        line=dict(
                            color=colors[i],
                            width=2 if dive == dives[-1] else 1.2,
                            ),
                        name='{}'.format(dive),
                        mode='lines'
                        ))
                    figs['descent_rate_v_pres'].add_trace(go.Scatter(
                        x=df_dive['rate'],
                        y=df_dive['pres'],
                        customdata=df_dive['dt_str'],
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>: Descent'.format(dive),
                            '%{customdata|%Y-%m-%d %H:%M:%S}Z',
                            'p = %{y:.1f} dBar',
                            'dp/dt = %{x:.2f} mBar s<sup>−1</sup>',
                            '<extra></extra>',
                            ]),                               
                        line=dict(
                            color=colors[i],
                            width=2 if dive == dives[-1] else 1.2,
                            ),
                        name='{}'.format(dive),
                        mode='lines'
                        ))
                    figs['descent_rate_v_time'].add_trace(go.Scatter(
                        x=np.round(df_dive['dt_ref_delta_sec'].astype(np.double)/60,2),
                        y=df_dive['rate'],
                        customdata=np.stack((df_dive['dt_str'], df_dive['pres']), -1),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>: Descent'.format(dive),
                            '%{customdata[0]|%Y-%m-%d %H:%M:%S}Z',
                            'Δt = %{x:.1f} min',
                            'p = %{customdata[1]:.1f} dBar',
                            'dp/dt = %{y:.2f} mBar s<sup>−1</sup>',
                            '<extra></extra>',
                            ]),                               
                        line=dict(
                            color=colors[i],
                            width=2 if dive == dives[-1] else 1.2,
                            ),
                        name='{}'.format(dive),
                        mode='lines'
                        ))
                except Exception as exc:
                    errstr = 'Failed to add traces to descent plots for float {}, dive {}'.format(float_id, dive)
                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                i=i+1
            
            # Add traces to average figures
               
            pre = 'descent_'   
            for x in [ 
                    ('rate', 
                    '<br>'.join([
                        'Dive <b>%{x}</b>: Descent',
                        'min = %{customdata[0]:.1f} mBar s<sup>−1</sup>',
                        'mean = %{y:.2f} mBar s<sup>−1</sup>',
                        'max = %{customdata[1]:.1f} mBar s<sup>−1</sup>',
                        'σ = %{customdata[2]:.2f} mBar s<sup>−1</sup>',
                        '<extra></extra>',
                        ]),
                    ) ]:
                var = x[0]
                dive, min, mean, max, std = df_dives_gb_mean.index.values, df_dives_gb_min[var], df_dives_gb_mean[var], df_dives_gb_max[var], df_dives_gb_std[var]
                hovertemplate = x[1]
                
                figs[pre+var+'_avg'].add_trace(go.Scatter(
                    x = np.vstack((dive, dive, [np.nan]*len(dive))).flatten('F'),
                    y = np.vstack((min, max, [np.nan]*len(dive))).flatten('F'),
                    hoverinfo='none',
                    line=dict(
                        color='rgb(194,204,204)',
                        width=1.5,
                        ),
                    mode='lines',
                    name='min./max.'
                    )) 
                figs[pre+var+'_avg'].add_trace(go.Scatter(
                    x = np.vstack((dive, dive, [np.nan]*len(dive))).flatten('F'),
                    y = np.vstack((np.maximum(mean - std, min), np.minimum(mean + std, max), [np.nan]*len(dive))).flatten('F'),
                    hoverinfo='none',
                    line=dict(
                        color='rgb(123,123,123)',
                        width=1.5,
                        ),                                
                    mode='lines',
                    name='±1σ',
                    ))   
                figs[pre+var+'_avg'].add_trace(go.Scatter(
                    x=dive,
                    y=mean,
                    customdata=np.stack((min, max, std), -1),
                    hovertemplate=hovertemplate,
                    line=dict(
                        color='rgb(0,0,0)',
                        width=1.2,
                        ), 
                    mode='lines',
                    name='mean',
                    ))
                
            figs['descent_sample_count'].add_trace(go.Bar(
                x=df_dives_gb.count().index.values,
                y=np.round((df_dives_gb.count()['pres'].values + 1) / 2),
                hovertemplate='<br>'.join([
                    'Dive <b>%{x}</b>: Descent',
                    '%{y:.0f} samples',
                    '<extra></extra>',
                    ]),
                marker=dict(
                    color='rgb(220,220,220)',
                    line=dict(
                        color='rgb(188, 188, 188)',
                        width=0.5,
                        ),
                    ),
                showlegend=False,
                )) 
                
            # Write plot files    
            
            fig_size = dict(
                descent_rate_avg = 'fig2',
                descent_sample_count = 'figWideXS',
                )
            
            for fig in figs.keys():
                
                fig_meta = WritePlotImageFiles(
                    id_str = fig, 
                    figure = figs[fig], 
                    float_id = float_id,
                    dpath_float = dpath_float,
                    category = 'descent',
                    # wide = False,
                    size = fig_size[fig] if fig in fig_size.keys() else 'fig',
                    ts_pos = [1.00, -0.06],
                    showlegend = True,
                    )
                if fig_meta is not None:
                    figs_meta.append(fig_meta)

                
            # Cleanup
            
            if 'colors' in locals(): del colors
            if 'df_dive' in locals(): del df_dive
            if 'df_dives' in locals(): del df_dives
            if 'df_dives_gb' in locals(): del df_dives_gb
            if 'dive' in locals(): del dive
            if 'fig' in locals(): del fig
            if 'fig_meta' in locals(): del fig_meta
            if 'figs' in locals(): del figs
            if 'i' in locals(): del i
            if 'rng' in locals(): del rng
            gc.collect()   

        except Exception as exc:
            errstr = 'Failed to generate descent plots for float {}'.format(float_id)
            if hasattr(args, 'halt') and args.halt:
                raise Exception(errstr)
            logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
    
    return figs_meta


def WriteDriftPlots(float_id, float_aggregate_data, dpath_float, dives, max_dive):
    """Write the aggregate drift plots for one float; return their figure metadata.

    Takes the shared plot-group parameters (float_id, float_aggregate_data, dpath_float, dives,
    max_dive) and uses float_id, float_aggregate_data, dpath_float and dives.

    Plots the 'drift' data as drift_pres, drift_temp, drift_saln, drift_dens and drift_sigma0, their
    per-dive averages drift_pres_avg ... drift_sigma0_avg, and drift_sample_count (category
    'drift').

    Returns the list of figure metadata dicts from WritePlotImageFiles, empty if there is no 'drift'
    data. A failure is logged and swallowed unless --halt-on-error (-H) is given.
    """
    
    figs_meta = []
    
    if not 'drift' in float_aggregate_data or len(float_aggregate_data['drift']) < 1:
        logger.warning('No drift data for float {}'.format(float_id))
    else:
    
        try: 
        
            # Create color range
            
            #colors = list(Color("#3333FF").range_to(Color("#FF3333"), len(dives)))
            #colors = [ 'rgb'+str(tuple([round(255*y) for y in x.rgb])) for x in colors]
            colors = [colorsys.hsv_to_rgb(x*.666/((len(dives)-1) or 1),.8,1) for x in range(len(dives))][::-1]
            colors = ['rgb'+str(tuple([round(255*y/5)*5 for y in x])) for x in colors]
            colors[len(dives)-1] = 'rgb(0,0,0)'
            
            # Preprocess profile data
                
            df_dives = float_aggregate_data['drift']

            df_dives.loc[
                (df_dives['pres'] <= -5 )|(df_dives['pres'] >= 3000)|df_dives['pres'].isna(),
                ['pres','dens','sigma0']] = np.nan
            df_dives.loc[
                (df_dives['saln'] <= 25 )|(df_dives['saln'] >= 40)|df_dives['saln'].isna(),
                ['saln','dens','sigma0']] = np.nan
            df_dives.loc[
                (df_dives['temp'] <= -5 )|(df_dives['temp'] >= 40)|df_dives['temp'].isna(),
                ['temp','dens','sigma0']] = np.nan
            
            df_dives = df_dives[~df_dives['pres'].isna()]
            if len(df_dives) < 1 or not df_dives['dt_ref_delta_sec'].notna().any():
                logger.warning('No usable drift data for float {}'.format(float_id))
                return figs_meta
            
            df_dives_gb = df_dives[["dive","pres","temp","saln","dens","sigma0"]].groupby(['dive'])
            df_dives_gb_min = df_dives_gb.min()
            df_dives_gb_max = df_dives_gb.max()
            df_dives_gb_mean = df_dives_gb.mean()
            df_dives_gb_std = df_dives_gb.std()
            
            # Calculate data ranges
            
            rng = dict(
                dens   = RangePercentile(df_dives['dens'].values, [99, 1]),
                dt_ref_delta_min = np.array([
                    0,
                    np.max(df_dives['dt_ref_delta_sec'][~df_dives['dt_ref_delta_sec'].isna()].values)/60
                    ]).astype(np.double),
                # pres   = np.array([np.nanmax(df_dives['pres'].values), 0 ]),
                pres   = np.percentile(df_dives['pres'].values, [100, 0]).astype(np.double),
                saln   = RangePercentile(df_dives['saln'].values, [1, 99]),
                sigma0 = RangePercentile(df_dives['sigma0'].values, [99, 1]),
                temp   = RangePercentile(df_dives['temp'].values, [1, 99]),
                )
            rng['dt_ref_delta_min']   = np.round(rng['dt_ref_delta_min']   + [ 0, 2], 0)
            rng['dens']   = np.round(rng['dens']   + [ 1.00,-1.00], 1)
            rng['pres']   = np.round(rng['pres']   + [ 1.00,-1.00], 0)
            rng['saln']   = np.round(rng['saln']   + [-0.95, 0.95], 2)
            rng['sigma0'] = np.round(rng['sigma0'] + [ 0.50,-0.50], 1)
            rng['temp']   = np.round(rng['temp']   + [-1.00, 1.00], 1)
            
            # Generate figures 
            
            figs = dict(
                drift_dens = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Drift In-situ Density'.format(float_id)),
                        xaxis=dict(
                            title='Time [minutes]',
                            autorange=False,
                            range=rng['dt_ref_delta_min']
                            ),
                        yaxis=dict(
                            title='In-situ Density Anomaly, ρ - 1000 [kg m<sup>−3</sup>]',
                            autorange=False,
                            range=rng['dens']
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                drift_pres = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Drift Pressure'.format(float_id)),
                        xaxis=dict(
                            title='Time [minutes]',
                            autorange=False,
                            range=rng['dt_ref_delta_min']
                            ),
                        yaxis=dict(
                            title='Pressure [dBar]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['pres'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                drift_saln = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Drift Salinity'.format(float_id)),
                        xaxis=dict(
                            title='Time [minutes]',
                            autorange=False,
                            range=rng['dt_ref_delta_min']
                            ),
                        yaxis=dict(
                            title='Salinity [PSU]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['saln'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                drift_sigma0 = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Drift Potential Density'.format(float_id)),
                        xaxis=dict(
                            title='Time [minutes]',
                            autorange=False,
                            range=rng['dt_ref_delta_min']
                            ),
                        yaxis=dict(
                            title='Potential Density Anomaly, σ<sub>Θ</sub> [kg m<sup>−3</sup>]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['sigma0'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                drift_temp = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Drift Temperature'.format(float_id)),
                        xaxis=dict(
                            title='Time [minutes]',
                            autorange=False,
                            range=rng['dt_ref_delta_min']
                            ),
                        yaxis=dict(
                            title='Temperature [°C]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['temp'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                drift_pres_avg = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Average Drift Pressure'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            # autorange=False,
                            # range=rng['dt_ref_delta_min']
                            ),
                        yaxis=dict(
                            title='Pressure [dBar]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['pres'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        legend=dict(
                            # title='Pressure',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                drift_temp_avg = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Average Drift Temperature'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            # autorange=False,
                            # range=rng['dt_ref_delta_min']
                            ),
                        yaxis=dict(
                            title='Temperature [°C]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['temp'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        legend=dict(
                            # title='Temperature',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                drift_saln_avg = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Average Drift Salinity'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            # autorange=False,
                            # range=rng['dt_ref_delta_min']
                            ),
                        yaxis=dict(
                            title='Salinity [PSU]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['saln'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        legend=dict(
                            # title='Salinity',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                drift_dens_avg = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Average Drift In-situ Density'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            # autorange=False,
                            # range=rng['dt_ref_delta_min']
                            ),
                        yaxis=dict(
                            title='In-situ Density Anomaly, ρ - 1000 [kg m<sup>−3</sup>]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['dens'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        legend=dict(
                            # title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                drift_sigma0_avg = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Average Drift Potential Density'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            # autorange=False,
                            # range=rng['dt_ref_delta_min']
                            ),
                        yaxis=dict(
                            title='Potential Density Anomaly, σ<sub>Θ</sub> [kg m<sup>−3</sup>]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['sigma0'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        legend=dict(
                            # title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                drift_sample_count = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: No. Drift Samples'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            # autorange=False,
                            # range=rng['dt_ref_delta_min']
                            ),
                        yaxis=dict(
                            title='Samples',
                            # ticklabelposition='inside',
                            # autorange=False,
                            # range=rng['temp'],
                            ),
                        bargap=0,
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                )
            
            # Add traces to figures
            
            i=0
            for dive in dives:
                try: 
            
                    df_dive = df_dives[df_dives['dive'] == dive]
                    
                    if len(df_dive) < 1:
                        logger.debug('No drift data for float {}, dive {}'.format(float_id, dive))
                        i=i+1
                        continue

                    if len(df_dive) == 1:
                        logger.warning('Only one drift point for float {}, dive {}'.format(float_id, dive))
                        i=i+1
                        continue
                    
                    figs['drift_dens'].add_trace(go.Scatter(
                        x=df_dive['dt_ref_delta_sec']/60,
                        y=df_dive['dens'],
                        customdata=np.stack((df_dive['dt_str'], df_dive['pres'], df_dive['temp'], df_dive['saln'], df_dive['sigma0']), -1),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>: Park/Drift'.format(dive),
                            '%{customdata[0]|%Y-%m-%d %H:%M:%S}Z',
                            'Δt = %{x:.1f} min',
                            'p = %{customdata[1]:.1f} dBar',
                            'S = %{customdata[3]:.3f} PSU',
                            'T = %{customdata[2]:.3f} °C',
                            'ρ − 1000 = %{y:.2f} kg m<sup>−3</sup>',
                            'σ<sub>Θ</sub> = %{customdata[4]:.2f} kg m<sup>−3</sup>',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color=colors[i],
                            width=2 if dive == dives[-1] else 1.2,
                            ),
                        name='{}'.format(dive),
                        mode='lines'
                        ))
                    figs['drift_pres'].add_trace(go.Scatter(
                        x=df_dive['dt_ref_delta_sec']/60,
                        y=df_dive['pres'],
                        customdata=np.stack((df_dive['dt_str'], df_dive['temp'], df_dive['saln'], df_dive['sigma0']), -1),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>: Park/Drift'.format(dive),
                            '%{customdata[0]|%Y-%m-%d %H:%M:%S}Z',
                            'Δt = %{x:.1f} min',
                            'p = %{y:.1f} dBar',
                            'S = %{customdata[2]:.3f} PSU',
                            'T = %{customdata[1]:.3f} °C',
                            'σ<sub>Θ</sub> = %{customdata[3]:.2f} kg m<sup>−3</sup>',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color=colors[i],
                            width=2 if dive == dives[-1] else 1.2,
                            ),
                        name='{}'.format(dive),
                        mode='lines'
                        ))
                    figs['drift_saln'].add_trace(go.Scatter(
                        x=df_dive['dt_ref_delta_sec']/60,
                        y=df_dive['saln'],
                        customdata=np.stack((df_dive['dt_str'], df_dive['pres'], df_dive['temp'], df_dive['sigma0']), -1),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>: Park/Drift'.format(dive),
                            '%{customdata[0]|%Y-%m-%d %H:%M:%S}Z',
                            'Δt = %{x:.1f} min',
                            'p = %{customdata[1]:.1f} dBar',
                            'S = %{y:.3f} PSU',
                            'T = %{customdata[2]:.3f} °C',
                            'σ<sub>Θ</sub> = %{customdata[3]:.2f} kg m<sup>−3</sup>',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color=colors[i],
                            width=2 if dive == dives[-1] else 1.2,
                            ),
                        name='{}'.format(dive),
                        mode='lines'
                        ))
                    figs['drift_sigma0'].add_trace(go.Scatter(
                        x=df_dive['dt_ref_delta_sec']/60,
                        y=df_dive['sigma0'],
                        customdata=np.stack((df_dive['dt_str'], df_dive['pres'], df_dive['temp'], df_dive['saln']), -1),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>: Park/Drift'.format(dive),
                            '%{customdata[0]|%Y-%m-%d %H:%M:%S}Z',
                            'Δt = %{x:.1f} min',
                            'p = %{customdata[1]:.1f} dBar',
                            'S = %{customdata[3]:.3f} PSU',
                            'T = %{customdata[2]:.3f} °C',
                            'σ<sub>Θ</sub> = %{y:.2f} kg m<sup>−3</sup>',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color=colors[i],
                            width=2 if dive == dives[-1] else 1.2,
                            ),
                        name='{}'.format(dive),
                        mode='lines'
                        ))
                    figs['drift_temp'].add_trace(go.Scatter(
                        x=df_dive['dt_ref_delta_sec']/60,
                        y=df_dive['temp'],
                        customdata=np.stack((df_dive['dt_str'], df_dive['pres'], df_dive['saln'], df_dive['sigma0']), -1),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>: Park/Drift'.format(dive),
                            '%{customdata[0]|%Y-%m-%d %H:%M:%S}Z',
                            'Δt = %{x:.1f} min',
                            'p = %{customdata[1]:.1f} dBar',
                            'S = %{customdata[2]:.3f} PSU',
                            'T = %{y:.3f} °C',
                            'σ<sub>Θ</sub> = %{customdata[3]:.2f} kg m<sup>−3</sup>',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color=colors[i],
                            width=2 if dive == dives[-1] else 1.2,
                            ),
                        name='{}'.format(dive),
                        mode='lines'
                        ))
                        
                except Exception as exc:
                    errstr = 'Failed to add traces to drift plots for float {}, dive {}'.format(float_id, dive)
                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                i=i+1
                
            # Add traces to average figures
               
               
            pre = 'drift_'   
            for x in [ 
                    ('pres', 
                    '<br>'.join([
                        'Dive <b>%{x}</b>: Park/Drift',
                        'min = %{customdata[0]:.1f} dBar',
                        'mean = %{y:.1f} dBar',
                        'max = %{customdata[1]:.1f} dBar',
                        'σ = %{customdata[2]:.1f} dBar',
                        '<extra></extra>',
                        ]),
                    ),
                    ('temp',
                    '<br>'.join([
                        'Dive <b>%{x}</b>: Park/Drift',
                        'min = %{customdata[0]:.3f} °C',
                        'mean = %{y:.3f} °C',
                        'max = %{customdata[1]:.3f} °C',
                        'σ = %{customdata[2]:.3f} °C',
                        '<extra></extra>',
                        ])                                
                    ),
                    ('saln',
                    '<br>'.join([
                        'Dive <b>%{x}</b>: Park/Drift',
                        'min = %{customdata[0]:.3f} PSU',
                        'mean = %{y:.3f} PSU',
                        'max = %{customdata[1]:.3f} PSU',
                        'σ = %{customdata[2]:.3f} PSU',
                        '<extra></extra>',
                        ])                              
                    ),
                    ('sigma0',
                    '<br>'.join([
                        'Dive <b>%{x}</b>: Park/Drift',
                        'min = %{customdata[0]:.2f} kg m<sup>−3</sup>',
                        'mean = %{y:.2f} kg m<sup>−3</sup>',
                        'max = %{customdata[1]:.2f} kg m<sup>−3</sup>',
                        'σ = %{customdata[2]:.2f} kg m<sup>−3</sup>',
                        '<extra></extra>',
                        ])                               
                    ),
                    ('dens',
                    '<br>'.join([
                        'Dive <b>%{x}</b>: Park/Drift',
                        'ρ − 1000 (in-situ density anomaly)',
                        'min = %{customdata[0]:.2f} kg m<sup>−3</sup>',
                        'mean = %{customdata[3]:.2f} kg m<sup>−3</sup>',
                        'max = %{customdata[1]:.2f} kg m<sup>−3</sup>',
                        'σ = %{customdata[2]:.2f} kg m<sup>−3</sup>',
                        '<extra></extra>',
                        ])                              
                    ) ]:
                var = x[0]
                dive, min, mean, max, std = df_dives_gb_mean.index.values, df_dives_gb_min[var], df_dives_gb_mean[var], df_dives_gb_max[var], df_dives_gb_std[var]
                hovertemplate = x[1]
                off = 0
                
                figs[pre+var+'_avg'].add_trace(go.Scatter(
                    x = np.vstack((dive, dive, [np.nan]*len(dive))).flatten('F'),
                    y = np.vstack((min, max, [np.nan]*len(dive))).flatten('F'),
                    hoverinfo='none',
                    line=dict(
                        color='rgb(194,204,204)',
                        width=1.5,
                        ),
                    mode='lines',
                    name='min./max.'
                    )) 
                figs[pre+var+'_avg'].add_trace(go.Scatter(
                    x = np.vstack((dive, dive, [np.nan]*len(dive))).flatten('F'),
                    y = np.vstack((np.maximum(mean - std, min), np.minimum(mean + std, max), [np.nan]*len(dive))).flatten('F'),
                    hoverinfo='none',
                    line=dict(
                        color='rgb(123,123,123)',
                        width=1.5,
                        ),                                
                    mode='lines',
                    name='±1σ',
                    ))   
                figs[pre+var+'_avg'].add_trace(go.Scatter(
                    x=dive,
                    y=mean,
                    customdata=np.stack((min + off, max + off, std, mean + off), -1),
                    hovertemplate=hovertemplate,
                    line=dict(
                        color='rgb(0,0,0)',
                        width=1.2,
                        ), 
                    mode='lines',
                    name='mean',
                    ))
            
            figs['drift_sample_count'].add_trace(go.Bar(
                x=df_dives_gb.count().index.values,
                y=df_dives_gb.count()['pres'],
                hovertemplate='<br>'.join([
                    'Dive <b>%{x}</b>: Park/Drift',
                    '%{y:.0f} samples',
                    '<extra></extra>',
                    ]),
                marker=dict(
                    color='rgb(220,220,220)',
                    line=dict(
                        color='rgb(188, 188, 188)',
                        width=0.5,
                        ),
                    ),
                showlegend=False,
                ))                             
                
            # Write plot files
            
            fig_size = dict(
                drift_dens_avg = 'fig2',
                drift_pres_avg = 'fig2',
                drift_saln_avg = 'fig2',
                drift_sample_count = 'figWideXS',
                drift_sigma0_avg = 'fig2',
                drift_temp_avg = 'fig2',
                )
            
            if not np.isfinite(rng['saln']).all():
                DropFigures(figs, [k for k in figs if re.match(r'drift_(saln|dens|sigma0)', k)], 'No salinity', float_id)
            for fig in list(figs.keys()):
                
                fig_meta = WritePlotImageFiles(
                    id_str = fig, 
                    figure = figs[fig], 
                    float_id = float_id,
                    dpath_float = dpath_float,
                    category = 'drift',
                    # wide = False,
                    size = fig_size[fig] if fig in fig_size.keys() else 'fig',
                    ts_pos = [1.00, -0.06],
                    showlegend = True,
                    )
                if fig_meta is not None:
                    figs_meta.append(fig_meta)
                
            # Cleanup
            
            if 'colors' in locals(): del colors
            if 'df_dive' in locals(): del df_dive
            if 'df_dives' in locals(): del df_dives
            if 'df_dives_gb' in locals(): del df_dives_gb
            if 'dive' in locals(): del dive
            if 'fig' in locals(): del fig
            if 'fig_meta' in locals(): del fig_meta
            if 'figs' in locals(): del figs
            if 'i' in locals(): del i
            if 'rng' in locals(): del rng
            gc.collect()     
            
        except Exception as exc:
            errstr = 'Failed to generate drift plots for float {}'.format(float_id)
            if hasattr(args, 'halt') and args.halt:
                raise Exception(errstr)
            logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
    
    return figs_meta


CASE_VAC_LIMITS_INHG = (3, 7)      # case vacuum range marked on the phase_vac plot

def HoverStr(values, fmt):
    """Return values (array-like or scalar) as an object array of strings formatted with fmt (a
    str.format pattern such as '{:.1f}'), with '-' for missing or non-finite values, for hover
    custom data shown with a plain %{customdata[i]} (no NaN in hovers)."""
    v = pd.to_numeric(pd.Series(np.atleast_1d(np.asarray(values, dtype=object)).ravel()),
                      errors='coerce').values.astype(np.double)
    return np.array([fmt.format(x) if np.isfinite(x) else '-' for x in v], dtype=object)

def PaddedRange(values, q=(1, 99), pad=0.05, decimals=1, zero=False):
    """Return a fixed axis range [lo, hi] from the finite values: the q percentiles
    (RangePercentile), widened by pad times their span on each side and rounded outward to
    decimals. zero=True starts the range at 0 (energies, durations). None if there are no finite
    values, so the caller can leave the axis on autorange."""
    lo, hi = RangePercentile(values, list(q))
    if not (np.isfinite(lo) and np.isfinite(hi)):
        return None
    if zero:
        lo = 0.0
    span = hi - lo
    p = pad * span if span > 0 else max(abs(hi) * pad, 10.0 ** -decimals)
    step = 10.0 ** -decimals
    lo = 0.0 if zero else np.floor((lo - p) / step) * step
    hi = np.ceil((hi + p) / step) * step
    return [round(float(lo), decimals), round(float(hi), decimals)]

def FixedRange(r):
    """Axis keyword arguments for a fixed range r from PaddedRange: autorange off and the range,
    or nothing (autorange) when r is None."""
    return dict(autorange=False, range=r) if r is not None else dict()

def AddCaseVacLimits(fig):
    """Draw CASE_VAC_LIMITS_INHG as dashed gray horizontal lines across a vacuum plot (y in inHg).

    The lines are layout shapes below the traces, so they are in the background and have no hover.
    """
    for vac in CASE_VAC_LIMITS_INHG:
        fig.add_shape(type='line', xref='paper', x0=0, x1=1, yref='y', y0=vac, y1=vac, layer='below',
                      line=dict(color='rgb(150,150,150)', width=1, dash='dash'))

def PumpOperationTraces(df_pump, col, scale, value_fmt):
    """Return stacked bar traces of a pump quantity per dive, one trace per pump operation.

    df_pump is the float's 'pump' aggregate, one row per pump operation in listing (time) order
    within each dive. Operation k of a dive (1 = first) goes in trace k, stacked bottom up, so the
    bar height is the dive total. col is the column to plot ('time' or 'energy'), scale its
    factor (1/1000 for kJ) and value_fmt the Plotly hover format of the value. Each segment is
    colored by the pressure of its pump operation in the bathymetry plot's blues (DEPTH_BLUES:
    light blue at the surface to dark blue at the float's deepest pump pressure, rounded up to
    100 dbar), gray if the pressure is invalid, outlined in faint gray so the light segments stand
    out from the background (no outlines above 150 dives, where they would hide the colors). An invisible trace carries the "Pump Pressure [dBar]" color bar, with
    the surface at the top like the depth color bar of the bathymetry plot. A last, invisible marker trace at the top of
    each bar gives the dive total its own line in the (x unified) hover label.
    """

    df = df_pump[['dive', 'pres', col]].copy()
    df['op'] = df.groupby('dive').cumcount() + 1
    n_ops = int(df['op'].max()) if len(df) else 0
    pres = pd.to_numeric(df['pres'], errors='coerce')
    pmax = float(np.ceil(max(pres.max(), 1) / 100) * 100) if pres.notna().any() else 100.0
    valid = pres.notna() & (pres >= -5)
    df['color'] = 'rgb(140,140,140)'
    if valid.any():
        df.loc[valid, 'color'] = plotly.colors.sample_colorscale(
            DEPTH_BLUES, list(1 - (pres[valid].clip(lower=0) / pmax).clip(0, 1)))
    # Outlines only while the bars are wide enough to show them (they wash out the colors when a
    # float has many dives and each bar is a few pixels wide)
    outline = 0.4 if df['dive'].nunique() <= 150 else 0
    traces = []
    for op in range(1, n_ops + 1):
        d = df[df['op'] == op]
        traces.append(go.Bar(
            x=d['dive'].values,
            y=d[col].values * scale,
            customdata=HoverStr(d['pres'].values, '{:.1f}'),
            hovertemplate='#{}: '.format(op) + value_fmt + ', p = %{customdata} dBar<extra></extra>',
            name='operation {}'.format(op),
            showlegend=False,
            marker=dict(color=list(d['color']), line=dict(color='rgba(90,90,90,0.35)', width=outline)),
            ))
    if n_ops:
        # Color bar only: an invisible marker carries the pressure scale, drawn as negative
        # pressure so the surface is at the top; the tick labels show positive pressures
        step = 100 if pmax <= 500 else 250 if pmax <= 1000 else 500
        ticks = list(range(0, int(pmax) + 1, step))
        traces.append(go.Scatter(
            x=[df['dive'].iloc[0]], y=[0], mode='markers', hoverinfo='skip', showlegend=False,
            marker=dict(size=0, opacity=0, color=[0], cmin=-pmax, cmax=0, colorscale=DEPTH_BLUES,
                        showscale=True,
                        colorbar=dict(title=dict(text='Pump Pressure [dBar]'), thickness=12,
                                      tickvals=[-t for t in ticks], ticktext=[str(t) for t in ticks])),
            name='pump pressure'))
        total = df.groupby('dive')[col].sum(min_count=1) * scale
        traces.append(go.Scatter(
            x=total.index.values,
            y=total.values,
            mode='markers',
            marker=dict(size=0, opacity=0),
            hovertemplate='Total: <b>' + value_fmt + '</b><extra></extra>',
            name='Total',
            showlegend=False,
            ))
    return traces

def WritePumpPlots(float_id, float_aggregate_data, dpath_float, dives, max_dive):
    """Write the aggregate pump plots for one float; return their figure metadata.

    Takes the shared plot-group parameters (float_id, float_aggregate_data, dpath_float, dives,
    max_dive) and uses float_id, float_aggregate_data, dpath_float and dives.

    Plots the 'pump' data as pump_pres, pump_volt, pump_curr, pump_power, pump_energy, pump_vac,
    pump_power_v_pres, pump_vac_v_pres, pump_vac_v_time, the per-dive pump_vac_avg, pump_volt_avg,
    pump_curr_avg, pump_power_avg, pump_energy_sum and pump_time_sum, and
    pump_energy_v_max_pres (category 'pump').

    Returns the list of figure metadata dicts from WritePlotImageFiles, empty if there is no 'pump'
    data. A failure is logged and swallowed unless --halt-on-error (-H) is given.
    """
    
    figs_meta = []
    
    if not 'pump' in float_aggregate_data or len(float_aggregate_data['pump']) < 1:
        logger.warning('No pump data for float {}'.format(float_id))
    else:
    
        try: 
        
            # Create color range
            
            #colors = list(Color("#3333FF").range_to(Color("#FF3333"), len(dives)))
            #colors = [ 'rgb'+str(tuple([round(255*y) for y in x.rgb])) for x in colors]
            colors = [colorsys.hsv_to_rgb(x*.666/((len(dives)-1) or 1),.8,1) for x in range(len(dives))][::-1]
            colors = ['rgb'+str(tuple([round(255*y/5)*5 for y in x])) for x in colors]
            colors[len(dives)-1] = 'rgb(0,0,0)'
            
            # Preprocess data
                
            df_dives = float_aggregate_data['pump']
            
            df_dives.loc[
                (df_dives['pres'] <= -5 )|(df_dives['pres'] >= 3000),
                ['pres', ]] = np.nan
            df_dives.loc[
                PumpCurrentInvalid(df_dives['curr']),
                ['curr', 'energy', 'power' ]] = np.nan
            
            df_dives_gb = df_dives.groupby(['dive'])
            df_dives_gb_min = df_dives_gb.min()
            df_dives_gb_max = df_dives_gb.max()
            df_dives_gb_mean = df_dives_gb.mean()
            df_dives_gb_std = df_dives_gb.std()
            df_dives_gb_sum = df_dives_gb.sum()
            # df_dives_gb_cs = df_dives_gb.cumsum()
            
            # Calculate data ranges
            
            # percentiles of a column's valid values; None (autorange) when it has none, as the
            # voltage, power and energy of a float that never sends a voltage (9035, 9036)
            def Pct(col, q):
                v = df_dives[col][~df_dives[col].isna()].values
                return np.percentile(v, q).astype(np.double) if len(v) else None
            rng = dict(
                curr   = None if Pct('curr', [99]) is None else np.array([0, Pct('curr', [99])[0]]).astype(np.double),
                pres   = np.array([np.max(df_dives['pres'][~df_dives['pres'].isna()].values), -10]).astype(np.double),
                time   = Pct('time', [1,99]),
                volt   = Pct('volt', [0,100]),
                power  = Pct('power', [1,99]),
                energy = None if Pct('energy', [99]) is None else np.array([0, Pct('energy', [99])[0]]).astype(np.double),
                num = np.array([0, np.max(df_dives_gb.count()['pres']) ]),
                )
            
            pad = lambda r, d, n: None if r is None else np.round(r + d, n)
            rng['pres']   = np.round(rng['pres']   + [10.00, 0.00], 0)
            rng['volt']   = pad(rng['volt'],   [-0.20, 0.20], 1)
            rng['curr']   = pad(rng['curr'],   [ 0.00, 0.20], 2)
            rng['power']  = pad(rng['power'],  [-1.00, 1.00], 1)
            rng['energy'] = pad(rng['energy'], [ 0.00,  200], 0)
            rng['num']    = np.round(rng['num']    + [-1.00, 1.00], 0)
            # Fixed ranges from the whole float (None: no data, the axis stays on autorange)
            rng['vac']        = PaddedRange(df_dives['vac'], decimals=1)
            rng['cum_time']   = PaddedRange(df_dives.groupby('dive')['time'].cumsum(), decimals=-1, zero=True)
            rng['max_pres']   = PaddedRange(df_dives_gb_max['pres'], decimals=-1)
            rng['energy_sum'] = PaddedRange(df_dives_gb_sum['energy'] / 1000, decimals=1, zero=True)

            # TODO Generate Figures
            
            figs = dict(
                pump_pres = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Pump Pressure'.format(float_id)),
                        xaxis=dict(
                            title='Pump #',
                            autorange=False,
                            range=rng['num']
                            ),
                        yaxis=dict(
                            title='Pressure [dBar]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['pres'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                pump_power_v_pres = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Pump Power vs. Pressure'.format(float_id)),
                        xaxis=dict(
                            title='Pressure [dBar]',
                            autorange=False,
                            range=[rng['pres'][1], rng['pres'][0]]
                            ),
                        yaxis=dict(
                            title='Power [W]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['power'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                pump_volt = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Pump Battery Voltage'.format(float_id)),
                        xaxis=dict(
                            title='Pump #',
                            autorange=False,
                            range=rng['num']
                            ),
                        yaxis=dict(
                            title='Voltage [V]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['volt'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                pump_curr = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Pump Battery Current'.format(float_id)),
                        xaxis=dict(
                            title='Pump #',
                            autorange=False,
                            range=rng['num']
                            ),
                        yaxis=dict(
                            title='Current [A]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['curr'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                pump_vac = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Internal Vacuum vs. Pump'.format(float_id)),
                        xaxis=dict(
                            title='Pump #',
                            autorange=False,
                            range=rng['num']
                            ),
                        yaxis=dict(
                            title='Vacuum [inHg]',
                            **FixedRange(rng['vac']),
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                pump_vac_v_pres = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Internal Vacuum vs. Pump Pressure'.format(float_id)),
                        yaxis=dict(
                            title='Pressure [dBar]',
                            autorange=False,
                            range= rng['pres'],
                            ),
                        xaxis=dict(
                            title='Vacuum [inHg]',
                            **FixedRange(rng['vac']),
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                pump_vac_v_time = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Internal Vacuum vs. Pump Time'.format(float_id)),
                        xaxis=dict(
                            title='Cumulative Pump Duration [seconds]',
                            **FixedRange(rng['cum_time']),
                            ),
                        yaxis=dict(
                            title='Vacuum [inHg]',
                            **FixedRange(rng['vac']),
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                pump_power = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Pump Power'.format(float_id)),
                        xaxis=dict(
                            title='Pump #',
                            autorange=False,
                            range=rng['num']
                            ),
                        yaxis=dict(
                            title='Power [W]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['power'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                pump_energy = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Pump Energy'.format(float_id)),
                        xaxis=dict(
                            title='Pump #',
                            autorange=False,
                            range=rng['num']
                            ),
                        yaxis=dict(
                            title='Energy [J]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['energy'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                pump_vac_avg = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Average Internal Vacuum (Pump)'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            # autorange=False,
                            # range=rng['dt_ref_delta_sec']
                            ),
                        yaxis=dict(
                            title='Vacuum [inHg]',
                            **FixedRange(rng['vac']),
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                pump_volt_avg = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Average Pump Battery Voltage'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            # autorange=False,
                            # range=rng['dt_ref_delta_sec']
                            ),
                        yaxis=dict(
                            title='Voltage [V]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['volt'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                pump_curr_avg = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Average Pump Battery Current'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            # autorange=False,
                            # range=rng['dt_ref_delta_sec']
                            ),
                        yaxis=dict(
                            title='Current [A]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['curr'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                pump_power_avg = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Average Pump Power'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            # autorange=False,
                            # range=rng['dt_ref_delta_sec']
                            ),
                        yaxis=dict(
                            title='Power [W]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['power'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                pump_energy_sum = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Total Pump Energy per Cycle'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            # autorange=False,
                            # range=rng['dt_ref_delta_sec']
                            ),
                        yaxis=dict(
                            title='Energy [kJ]',
                            # ticklabelposition='inside',
                            # autorange=False,
                            # range=rng['power'],
                            ),
                        bargap=0,
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        barmode='stack',
                        hovermode='x unified',
                        legend=dict(traceorder='reversed'),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                pump_time_sum = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Total Pump Duration per Cycle'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            # autorange=False,
                            # range=rng['dt_ref_delta_sec']
                            ),
                        yaxis=dict(
                            title='Duration [seconds]',
                            # ticklabelposition='inside',
                            # autorange=False,
                            # range=rng['power'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        bargap=0,
                        barmode='stack',
                        hovermode='x unified',
                        legend=dict(traceorder='reversed'),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                pump_energy_v_max_pres = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Total Pump Energy vs. Maximum Pressure'.format(float_id)),
                        xaxis=dict(
                            title='Maximum Pressure [dBar]',
                            **FixedRange(rng['max_pres']),
                            ),
                        yaxis=dict(
                            title='Energy [kJ]',
                            **FixedRange(rng['energy_sum']),
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                )
            
            # TODO Add traces to figures
            
            i=0
            for dive in dives:
                
                try:
                    df_dive = df_dives[df_dives['dive'] == dive]
                    df_dive = df_dive.reset_index()
                    
                    if len(df_dive) < 1: 
                        logger.debug('No pump data for float {}, dive {}'.format(float_id, dive))
                        i=i+1
                        continue
                    
                    marker_size = (df_dive['time'].values.astype(np.double) - rng['time'][0]) / rng['time'][1] * 20 + 5; 
                    marker_size = np.where(marker_size < 25, marker_size, 25)
                    marker_size = np.where(marker_size > 5, marker_size, 5)
                    marker_size = np.round(marker_size, 0)
                    
                    # Hover values preformatted as strings, '-' where missing (no NaN in hovers)
                    h_time = HoverStr(df_dive['time'], '{:.0f}')
                    h_pres = HoverStr(df_dive['pres'], '{:.1f}')
                    h_volt = HoverStr(df_dive['volt'], '{:.2f}')
                    h_curr = HoverStr(df_dive['curr'], '{:.3f}')
                    h_power = HoverStr(df_dive['power'], '{:.2f}')
                    h_energy = HoverStr(df_dive['energy'], '{:.1f}')
                    h_cumt = HoverStr(df_dive['time'].cumsum(), '{:.0f}')
                    
                    figs['pump_pres'].add_trace(go.Scatter(
                        # x=df_dive['dt_ref_delta_sec'],
                        y=df_dive['pres'],
                        customdata=np.stack(
                            (
                                h_time,
                                h_volt,
                                h_curr,
                                h_power,
                                h_energy, ),
                            -1
                            ),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            't = %{customdata[0]} s',
                            'p = %{y:.1f} dBar',
                            'V = %{customdata[1]} V',
                            'I = %{customdata[2]} A',
                            'P = %{customdata[3]} W',
                            'E = %{customdata[4]} J',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color=colors[i],
                            width=1,
                            ),
                        marker=dict(
                            color=colors[i],
                            line=dict(
                                color='rgb(0, 0, 0)',
                                width = 0.3,
                                ),
                            size=marker_size,
                            ),
                        mode='lines+markers',
                        name='{}'.format(dive),
                        opacity=0.7,
                        ))
                    
                    figs['pump_power_v_pres'].add_trace(go.Scatter(
                        x=df_dive['pres'],
                        y=df_dive['power'],
                        customdata=np.stack(
                            (
                                h_time,
                                h_volt,
                                h_curr,
                                h_energy,
                                df_dive.index.values
                                ), 
                            -1
                            ),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            't = %{customdata[0]} s',
                            'p = %{x:.1f} dBar',
                            'pump = %{customdata[4]}',
                            'V = %{customdata[1]} V',
                            'I = %{customdata[2]} A',
                            'P = %{y:.2f} W',
                            'E = %{customdata[3]} J',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color=colors[i],
                            width=1,
                            ),
                        marker=dict(
                            color=colors[i],
                            line=dict(
                                color='rgb(0, 0, 0)',
                                width = 0.3,
                                ),
                            size=marker_size,
                            ),
                        mode='markers',
                        name='{}'.format(dive),
                        opacity=0.7,
                        ))

                    figs['pump_volt'].add_trace(go.Scatter(
                        # x=df_dive['dt_ref_delta_sec'],
                        y=df_dive['volt'],
                        customdata=np.stack(
                            (
                                h_pres,
                                h_time,
                                h_curr,
                                h_power,
                                h_energy, ),
                            -1
                            ),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            't = %{customdata[1]} s',
                            'p = %{customdata[0]} dBar',
                            'V = %{y:.2f} V',
                            'I = %{customdata[2]} A',
                            'P = %{customdata[3]} W',
                            'E = %{customdata[4]} J',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color=colors[i],
                            width=1,
                            ),
                        marker=dict(
                            color=colors[i],
                            line=dict(
                                color='rgb(0, 0, 0)',
                                width = 0.3,
                                ),
                            size=marker_size,
                            ),
                        mode='lines+markers',
                        name='{}'.format(dive),
                        opacity=0.7,
                        ))

                    figs['pump_curr'].add_trace(go.Scatter(
                        # x=df_dive['dt_ref_delta_sec'],
                        y=df_dive['curr'],
                        customdata=np.stack(
                            (
                                h_pres,
                                h_time,
                                h_volt,
                                h_power,
                                h_energy, ),
                            -1
                            ),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            't = %{customdata[1]} s',
                            'p = %{customdata[0]} dBar',
                            'V = %{customdata[2]} V',
                            'I = %{y:.3f} A',
                            'P = %{customdata[3]} W',
                            'E = %{customdata[4]} J',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color=colors[i],
                            width=1,
                            ),
                        marker=dict(
                            color=colors[i],
                            line=dict(
                                color='rgb(0, 0, 0)',
                                width = 0.3,
                                ),
                            size=marker_size,
                            ),
                        mode='lines+markers',
                        name='{}'.format(dive),
                        opacity=0.7,
                        ))

                    figs['pump_power'].add_trace(go.Scatter(
                        # x=df_dive['dt_ref_delta_sec'],
                        y=df_dive['power'],
                        customdata=np.stack(
                            (
                                h_pres,
                                h_time,
                                h_volt,
                                h_curr,
                                h_energy, ),
                            -1
                            ),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            't = %{customdata[1]} s',
                            'p = %{customdata[0]} dBar',
                            'V = %{customdata[2]} V',
                            'I = %{customdata[3]} A',
                            'P = %{y:.2f} W',
                            'E = %{customdata[4]} J',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color=colors[i],
                            width=1,
                            ),
                        marker=dict(
                            color=colors[i],
                            line=dict(
                                color='rgb(0, 0, 0)',
                                width = 0.3,
                                ),
                            size=marker_size,
                            ),
                        mode='lines+markers',
                        name='{}'.format(dive),
                        opacity=0.7,
                        ))

                    figs['pump_energy'].add_trace(go.Scatter(
                        # x=df_dive['dt_ref_delta_sec'],
                        y=df_dive['energy'],
                        customdata=np.stack(
                            (
                                h_pres,
                                h_time,
                                h_volt,
                                h_curr,
                                h_power,
                                ), 
                            -1
                            ),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            't = %{customdata[1]} s',
                            'p = %{customdata[0]} dBar',
                            'V = %{customdata[2]} V',
                            'I = %{customdata[3]} A',
                            'P = %{customdata[4]} W',
                            'E = %{y:.1f} J',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color=colors[i],
                            width=1,
                            ),
                        marker=dict(
                            color=colors[i],
                            line=dict(
                                color='rgb(0, 0, 0)',
                                width = 0.3,
                                ),
                            size=marker_size,
                            ),
                        mode='lines+markers',
                        name='{}'.format(dive),
                        opacity=0.7,
                        ))
                    
                    figs['pump_vac'].add_trace(go.Scatter(
                        # x=df_dive['dt_ref_delta_sec'],
                        y=df_dive['vac'],
                        customdata=np.stack(
                            (
                                h_pres,
                                h_time,
                                h_cumt,
                                # df_dive['curr_adj'], 
                                # df_dive['power'], 
                                # df_dive['power'], 
                                ), 
                            -1
                            ),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            't = %{customdata[1]} s',
                            'Σt = %{customdata[2]} s',
                            'p = %{customdata[0]} dBar',
                            'vac = %{y:.2f} inHg',
                            '<extra></extra>',
                            # 't = %{customdata[1]} s',
                            # 'V = %{customdata[2]} V',
                            # 'I = %{customdata[3]} A',
                            # 'P = %{customdata[4]} W',
                            # 'E = %{y:.1f} J',
                            ]),
                        line=dict(
                            color=colors[i],
                            width=1,
                            ),
                        name='{}'.format(dive),
                        marker=dict(
                            color=colors[i],
                            line=dict(
                                color='rgb(0, 0, 0)',
                                width = 0.3,
                                ),
                            size=marker_size,
                            ),
                        mode='lines+markers',
                        opacity=0.7,
                        ))

                    figs['pump_vac_v_pres'].add_trace(go.Scatter(
                        y=df_dive['pres'],
                        x=df_dive['vac'],
                        customdata=np.stack(
                            (
                                df_dive.index.values,
                                h_time,
                                h_cumt,
                                # df_dive['volt'], 
                                # df_dive['curr_adj'], 
                                # df_dive['power'], 
                                # df_dive['power'], 
                                ), 
                            -1
                            ),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            't = %{customdata[1]} s',
                            'Σt = %{customdata[2]} s',
                            'p = %{y:.1f} dBar',
                            'pump = %{customdata[0]}',
                            'vac = %{x:.2f} inHg',
                            '<extra></extra>',
                            # 't = %{customdata[1]} s',
                            # 'V = %{customdata[2]} V',
                            # 'I = %{customdata[3]} A',
                            # 'P = %{customdata[4]} W',
                            # 'E = %{y:.1f} J',
                            ]),
                        line=dict(
                            color=colors[i],
                            width=1,
                            ),
                        name='{}'.format(dive),
                        marker=dict(
                            color=colors[i],
                            line=dict(
                                color='rgb(0, 0, 0)',
                                width = 0.3,
                                ),
                            size=marker_size,
                            ),
                        mode='lines+markers',
                        opacity=0.7,
                        ))
                    
                    figs['pump_vac_v_time'].add_trace(go.Scatter(
                        x=df_dive['time'].cumsum(),
                        y=df_dive['vac'],
                        customdata=np.stack(
                            (
                                df_dive.index.values,
                                h_pres,
                                h_time,
                                # df_dive['volt'], 
                                # df_dive['curr_adj'], 
                                # df_dive['power'], 
                                # df_dive['power'], 
                                ), 
                            -1
                            ),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            't = %{customdata[2]} s',
                            'Σt = %{x:.0f} s',
                            'p = %{customdata[1]} dBar',
                            'pump = %{customdata[0]}',
                            'vac = %{y:.2f} inHg',
                            '<extra></extra>',
                            # 't = %{customdata[1]} s',
                            # 'V = %{customdata[2]} V',
                            # 'I = %{customdata[3]} A',
                            # 'P = %{customdata[4]} W',
                            # 'E = %{y:.1f} J',
                            ]),
                        line=dict(
                            color=colors[i],
                            width=1,
                            ),
                        name='{}'.format(dive),
                        marker=dict(
                            color=colors[i],
                            line=dict(
                                color='rgb(0, 0, 0)',
                                width = 0.3,
                                ),
                            size=marker_size,
                            ),
                        mode='lines+markers',
                        opacity=0.7,
                        ))

                    
                    figs['pump_energy_v_max_pres'].add_trace(go.Scatter(
                        x=[df_dives_gb_max['pres'][dive]],
                        y=[df_dives_gb_sum['energy'][dive]/1000],
                        customdata=np.stack(
                            (
                                [ df_dives_gb.count()['pres'][dive] ], 
                                [ df_dives_gb_sum['time'][dive] ], 
                                ),
                            -1
                            ),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            'Σt = %{customdata[1]:.0f} s',
                            'max. p = %{x:.1f} dBar',
                            'ΣE = %{y:.3f} kJ',
                            'no. pumps = %{customdata[0]:.0f}',
                            '<extra></extra>',
                            ]),
                        name='{}'.format(dive),
                        opacity = 0.6,
                        marker = dict(
                            color=colors[i],
                            line=dict(
                                color='rgb(0, 0, 0)',
                                width = 0.5,
                                ),
                            size=18, 
                            ),
                        mode='markers',
                        ))
                    
                except Exception as exc:
                    errstr = 'Failed to add traces to pump plots for float {}, dive {}'.format(float_id, dive)
                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                
                i=i+1
                
            
            # Add traces to average figures
            
            pre='pump_'
            # (variable, unit, hover format): min, max and σ are preformatted ('-' for NaN, e.g. the
            # σ of a dive with one pump operation); the mean is the plotted y
            for var, unit, fmt in [
                    ('vac',   'inHg', '.2f'),
                    ('volt',  'V',    '.2f'),
                    ('curr',  'A',    '.3f'),
                    ('power', 'W',    '.2f'),
                    ]:
                
                dive, min, mean, max, std = df_dives_gb_mean.index.values, df_dives_gb_min[var], df_dives_gb_mean[var], df_dives_gb_max[var], df_dives_gb_std[var]
                hovertemplate = '<br>'.join([
                    'Dive <b>%{x}</b>',
                    'min = %{{customdata[0]}} {}'.format(unit),
                    'mean = %{{y:{}}} {}'.format(fmt, unit),
                    'max = %{{customdata[1]}} {}'.format(unit),
                    'σ = %{{customdata[2]}} {}'.format(unit),
                    '<extra></extra>',
                    ])
                hover_cd = np.stack([HoverStr(v, '{:' + fmt + '}') for v in (min, max, std)], -1)
                
                figs[pre+var+'_avg'].add_trace(go.Scatter(
                    x = np.vstack((dive, dive, [np.nan]*len(dive))).flatten('F'),
                    y = np.vstack((min, max, [np.nan]*len(dive))).flatten('F'),
                    hoverinfo='none',
                    line=dict(
                        color='rgb(194,204,204)',
                        width=1.5,
                        ),
                    mode='lines',
                    name='min./max.'
                    )) 
                figs[pre+var+'_avg'].add_trace(go.Scatter(
                    x = np.vstack((dive, dive, [np.nan]*len(dive))).flatten('F'),
                    y = np.vstack((np.maximum(mean - std, min), np.minimum(mean + std, max), [np.nan]*len(dive))).flatten('F'),
                    hoverinfo='none',
                    line=dict(
                        color='rgb(123,123,123)',
                        width=1.5,
                        ),                                
                    mode='lines',
                    name='±1σ',
                    ))   
                figs[pre+var+'_avg'].add_trace(go.Scatter(
                    x=dive,
                    y=mean,
                    customdata=hover_cd,
                    hovertemplate=hovertemplate,
                    line=dict(
                        color='rgb(0,0,0)',
                        width=1.2,
                        ), 
                    mode='lines',
                    name='mean',
                    ))
            
            # Total energy and duration per cycle, stacked by pump operation (in dive order)

            for trace in PumpOperationTraces(df_dives, 'energy', 1/1000, '%{y:.3f} kJ'):
                figs['pump_energy_sum'].add_trace(trace)
            for trace in PumpOperationTraces(df_dives, 'time', 1, '%{y:.0f} s'):
                figs['pump_time_sum'].add_trace(trace)

                
            # Write plot files
            
            fig_size = dict(
                pump_volt_avg = 'fig2',
                pump_curr_avg = 'fig2',
                pump_power_avg = 'fig2',
                pump_vac_avg = 'fig2',
                pump_time_sum = 'figWideXS',
                pump_energy_sum = 'figWideXS',
                )

            # Write plot files

            for fig in figs.keys():
                
                fig_meta = WritePlotImageFiles(
                    id_str = fig, 
                    figure = figs[fig], 
                    float_id = float_id,
                    dpath_float = dpath_float,
                    category = 'pump',
                    # wide = False,
                    size = fig_size[fig] if fig in fig_size.keys() else 'fig',
                    ts_pos = [1.00, -0.06],
                    showlegend = fig not in ('pump_energy_sum', 'pump_time_sum'),
                    )
                if fig_meta is not None:
                    figs_meta.append(fig_meta)
                
            # TODO Cleanup
            
            if 'colors' in locals(): del colors
            if 'df_dive' in locals(): del df_dive
            if 'df_dives' in locals(): del df_dives
            if 'df_dives_gb' in locals(): del df_dives_gb
            if 'dive' in locals(): del dive
            if 'fig' in locals(): del fig
            if 'fig_meta' in locals(): del fig_meta
            if 'figs' in locals(): del figs
            if 'i' in locals(): del i
            if 'rng' in locals(): del rng
            gc.collect()   
            
        except Exception as exc:
            errstr = 'Failed generate pump plots for float {}'.format(float_id)
            if hasattr(args, 'halt') and args.halt:
                raise Exception(errstr)
            logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
    
    return figs_meta


def WriteAirPumpPlots(float_id, float_aggregate_data, dpath_float, dives, max_dive):
    """Write the aggregate air pump plots for one float; return their figure metadata.

    Takes the shared plot-group parameters (float_id, float_aggregate_data, dpath_float, dives,
    max_dive) and uses float_id, float_aggregate_data and dpath_float.

    Plots the 'engineering_data' air pump fields (category 'air', shown in the Air Pump section):
    air_pump_duration, the surface air pump run time of each dive (APRunT), and
    air_pump_pres, the maximum air bladder pressure of each dive (AirBladMxP) with the
    air-assist minimum and maximum pressures of the mission configuration (SAN, SAX) as steps.
    Both also show the air pump test of BIT messages (duration, maximum pressure) as markers.
    The configured air-assist duration (SAO) is in the duration plot's hover text; it is a
    limit an order of magnitude above the run times, so it is not drawn.

    Returns the list of figure metadata dicts from WritePlotImageFiles, empty if no dive has air
    pump data. A failure is logged and swallowed unless --halt-on-error (-H) is given.
    """

    figs_meta = []

    df_eng = float_aggregate_data.get('engineering_data')
    if df_eng is None or 'surface.air_pump_runtime_s' not in df_eng.columns \
            or df_eng['surface.air_pump_runtime_s'].notna().sum() < 1:
        logger.debug('No air pump data for float {}'.format(float_id))
        return figs_meta

    try:

        # Preprocess data: one row per dive, the last reported values

        cols = [c for c in ('surface.air_pump_runtime_s', 'surface.air_bladder_max_pres_psi',
                            'bit.air_pump_test_s', 'bit.air_pump_max_pres_psi') if c in df_eng.columns]
        df_air = df_eng[['dive'] + cols].apply(pd.to_numeric, errors = 'coerce')
        df_air = df_air[df_air['dive'].notna()].groupby('dive').last()
        df_air = df_air.reindex(columns = ['surface.air_pump_runtime_s', 'surface.air_bladder_max_pres_psi',
                                           'bit.air_pump_test_s', 'bit.air_pump_max_pres_psi'])

        # Mission air-assist settings by dive, carried forward to the following dives. Unset
        # configurations (SAM 255, sent before a mission is loaded) are skipped.

        df_cfg = None
        df_mission = float_aggregate_data.get('mission')
        if df_mission is not None and all(k in df_mission.columns for k in ('dive', 'SAM', 'SAN', 'SAX', 'SAO')):
            df_cfg = df_mission[['dive', 'SAM', 'SAN', 'SAX', 'SAO']].apply(pd.to_numeric, errors = 'coerce')
            df_cfg = df_cfg[df_cfg['dive'].notna() & df_cfg['SAM'].isin([0, 1])].groupby('dive').last()
            if len(df_cfg) > 0:
                all_dives = range(int(min(df_cfg.index.min(), df_air.index.min())),
                                  int(max(df_cfg.index.max(), df_air.index.max())) + 1)
                df_cfg = df_cfg.reindex(all_dives).ffill()
            else:
                df_cfg = None
        sao = df_cfg['SAO'].reindex(df_air.index) if df_cfg is not None else pd.Series(np.nan, index = df_air.index)

        # Generate figures. The x axis starts at dive 0 (pre-mission dives are off the default
        # range); the pressure axis starts at 0.

        layout = dict(
            showlegend = False,
            xaxis=dict(
                title='Dive',
                range=[-0.5, max(df_air.index.max(), 0) + 0.5],
                ),
            hoverlabel=dict(
                font=dict(
                    family='Consolas, monospace',
                    size=14,
                    ),
                ),
            bargap=0,
            hovermode='x',
            plot_bgcolor='white',
            margin=dict(l=10,r=10,b=20,t=50,pad=4)
            )
        figs = dict(
            air_pump_duration = go.Figure(layout=dict(layout,
                title = dict(text='{}: Air Pump Duration'.format(float_id)),
                # Sized to the dives in the default x range, so the pre-mission BIT tests
                # (several minutes) do not flatten the run times
                yaxis=dict(title='Duration [seconds]', range=[0, 1.1 * np.nanmax(np.append(
                    df_air.loc[df_air.index >= 0, ['surface.air_pump_runtime_s', 'bit.air_pump_test_s']].values.ravel(), 1))]),
                )),
            air_pump_pres = go.Figure(layout=dict(layout,
                title = dict(text='{}: Air Bladder Pressure'.format(float_id)),
                yaxis=dict(title='Pressure [PSI]', rangemode='tozero'),
                )),
            )

        # Add traces to figures

        figs['air_pump_duration'].add_trace(go.Bar(
            x=df_air.index.values,
            y=df_air['surface.air_pump_runtime_s'],
            customdata=HoverStr(sao.values, '{:.0f}'),
            hovertemplate='<br>'.join([
                'Dive <b>%{x}</b>',
                't = %{y:.0f} s (surface)',
                'SAO = %{customdata} s',
                '<extra></extra>',
                ]),
            marker=dict(
                color='rgb(220,220,220)',
                line=dict(
                    color='rgb(188, 188, 188)',
                    width=0.5,
                    ),
                ),
            name='surface',
            ))
        figs['air_pump_pres'].add_trace(go.Scatter(
            x=df_air.index.values,
            y=df_air['surface.air_bladder_max_pres_psi'],
            hovertemplate='Dive <b>%{x}</b><br>surface max. = %{y:.3f} PSI<extra></extra>',
            line=dict(
                color='rgb(0,0,0)',
                width=1.2,
                ),
            marker=dict(
                color='rgb(0,0,0)',
                size=3,
                ),
            mode='lines+markers',
            name='surface max.',
            ))

        if df_cfg is not None:
            for key, label, color in (('SAX', 'SAX (max.)', 'rgb(255,0,0)'), ('SAN', 'SAN (min.)', 'rgb(0,0,255)')):
                figs['air_pump_pres'].add_trace(go.Scatter(
                    x=df_cfg.index.values,
                    y=df_cfg[key],
                    hovertemplate='Dive <b>%{x}</b><br>' + label + ' = %{y:.3f} PSI<extra></extra>',
                    line=dict(
                        color=color,
                        width=1.5,
                        dash='dash',
                        shape='hv',
                        ),
                    mode='lines',
                    name=label,
                    ))

        df_bit = df_air[df_air['bit.air_pump_test_s'].notna() | df_air['bit.air_pump_max_pres_psi'].notna()]
        if len(df_bit) > 0:
            for fig, col, fmt in (('air_pump_duration', 'bit.air_pump_test_s', 't = %{y:.0f} s (BIT test)'),
                                  ('air_pump_pres', 'bit.air_pump_max_pres_psi', 'BIT test max. = %{y:.3f} PSI')):
                figs[fig].add_trace(go.Scatter(
                    x=df_bit.index.values,
                    y=df_bit[col],
                    hovertemplate='Dive <b>%{x}</b><br>' + fmt + '<extra></extra>',
                    marker=dict(
                        color='rgb(255,140,0)',
                        size=7,
                        symbol='diamond',
                        ),
                    mode='markers',
                    name='BIT test',
                    ))

        # No bladder pressure (surface or BIT) at all: the plot would show only the SAX/SAN steps

        if not any(np.isfinite(pd.to_numeric(df_air[col], errors='coerce')).any()
                   for col in ('surface.air_bladder_max_pres_psi', 'bit.air_pump_max_pres_psi')
                   if col in df_air.columns):
            DropFigures(figs, ['air_pump_pres'], 'No air bladder pressure', float_id)

        # Write plot files

        for fig in figs.keys():

            fig_meta = WritePlotImageFiles(
                id_str = fig,
                figure = figs[fig],
                float_id = float_id,
                dpath_float = dpath_float,
                category = 'air',
                size = 'figWideXS',
                ts_pos = [1.00, -0.06],
                showlegend = True,
                )
            if fig_meta is not None:
                figs_meta.append(fig_meta)

        # Cleanup

        if 'figs' in locals(): del figs
        if 'df_air' in locals(): del df_air
        if 'df_cfg' in locals(): del df_cfg
        gc.collect()

    except Exception as exc:
        errstr = 'Failed to generate air pump plots for float {}'.format(float_id)
        if hasattr(args, 'halt') and args.halt:
            raise Exception(errstr)
        logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))

    return figs_meta


def WriteEngineeringPlots(float_id, float_aggregate_data, dpath_float, dives, max_dive):
    """Write the aggregate engineering plots for one float; return their figure metadata.

    Takes the shared plot-group parameters (float_id, float_aggregate_data, dpath_float, dives,
    max_dive) and uses float_id, float_aggregate_data and dpath_float.

    Plots phase_vac and pump_first_duration (category 'pump', Hydraulic System section):
    phase_vac, the case vacuum at the start (vac0) and end (vac1) of the descent, drift, ascent
    and surface phases, from the 'engineering_data' sections: one line per dive across the eight
    phase points (x axis 'Descent start' ... 'Surface end'), colored by dive, the last in black;
    pump_first_duration, the duration of each dive's first pump (the first 'pump' record, the
    first descent pump) as bars, with the mission's first descent pump duration (DFT<phase>) as a
    dashed step across the bars of the dives that transmitted their mission configuration only
    (broken elsewhere), and the descent and drift seek
    pump time adjustments (seekPumpAdjT) on a second y axis.

    Returns the list of figure metadata dicts from WritePlotImageFiles, empty if there is no data
    for either plot. A failure is logged and swallowed unless --halt-on-error (-H) is given.
    """

    figs_meta = []
    figs = dict()
    fig_size = dict()

    df_eng = float_aggregate_data.get('engineering_data')
    df_pump = float_aggregate_data.get('pump')

    hoverlabel = dict(
        font=dict(
            family='Consolas, monospace',
            size=14,
            ),
        )

    try:

        # Case vacuum at the start and end of each phase

        phases = [(sec, label) for sec, label in (('descent', 'Descent'), ('drift', 'Park/Drift'),
                                                  ('ascent', 'Ascent'), ('surface', 'Surface'))
                  if df_eng is not None and sec + '.vac0' in df_eng.columns]
        if phases:

            cols = [sec + '.' + v for sec, _ in phases for v in ('vac0', 'vac1') if sec + '.' + v in df_eng.columns]
            df_vac = df_eng[['dive'] + cols].apply(pd.to_numeric, errors = 'coerce')
            df_vac = df_vac[df_vac['dive'].notna()].groupby('dive').last()
            # Fill values are already NaN (RemoveFillValues); values out of range (below 0, 30 inHg
            # or more) are gaps too. A real 0.00 inHg is kept.
            df_vac = df_vac.where((df_vac >= 0) & (df_vac < 30))

            # One line per dive through the cycle's phase points, in the float's dive colors
            # (blue for the first dive to red, the latest dive in black, by position in dives),
            # so each dive has the same color as in the other plots
            points = [(sec + '.' + v, '{} {}'.format(label, name))
                      for sec, label in phases for v, name in (('vac0', 'start'), ('vac1', 'end'))
                      if sec + '.' + v in df_vac.columns]
            df_vac = df_vac[[c for c, _ in points]].dropna(how = 'all')
            vac_dives = df_vac.index.values
            colors = [colorsys.hsv_to_rgb(x*.666/((len(dives)-1) or 1),.8,1) for x in range(len(dives))][::-1]
            colors = ['rgb'+str(tuple([round(255*y/5)*5 for y in x])) for x in colors]
            if len(dives) > 0:
                colors[len(dives)-1] = 'rgb(0,0,0)'
            color_of = { int(d): colors[k] for k, d in enumerate(dives) }

            # Each phase's start and end are joined, with a gap (and a blank x position) between
            # phases: the start of phase k is at x = 3k, its end at 3k + 1.
            xpos = [3 * (j // 2) + j % 2 for j in range(len(points))]
            x_gapped, labels_gapped = [], []
            for j, (x, (_, label)) in enumerate(zip(xpos, points)):
                if j > 0 and x - xpos[j-1] > 1:
                    x_gapped.append(None)
                    labels_gapped.append(None)
                x_gapped.append(x)
                labels_gapped.append(label)

            fig = go.Figure(
                layout=dict(
                    showlegend = False,
                    title = dict(text='{}: Case Vacuum through the Dive Cycle'.format(float_id)),
                    xaxis=dict(
                        title='Phase',
                        tickvals=xpos,
                        ticktext=[label for _, label in points],
                        # Padding so the markers at either end are drawn whole
                        range=[min(xpos) - 0.3, max(xpos) + 0.3],
                        ),
                    yaxis=dict(
                        title='Vacuum [inHg]',
                        rangemode='tozero',
                        ),
                    hoverlabel=hoverlabel,
                    legend=dict(
                        title='Dive',
                        ),
                    plot_bgcolor='white',
                    margin=dict(l=10,r=10,b=20,t=50,pad=4)
                    )
                )
            for dive in vac_dives:
                color = color_of.get(int(dive), 'rgb(128,128,128)')
                values = iter(df_vac.loc[dive].values)
                fig.add_trace(go.Scatter(
                    x=x_gapped,
                    y=[None if x is None else next(values) for x in x_gapped],
                    text=labels_gapped,
                    hovertemplate='<br>'.join([
                        'Dive <b>{:d}</b>: %{{text}}'.format(int(dive)),
                        'vac = %{y:.2f} inHg',
                        '<extra></extra>',
                        ]),
                    # Styled as the pump plots (pump_vac, pump_pres, ...): thin line, outlined
                    # markers, 0.7 opacity. There, marker size shows the pump time; here it is fixed.
                    line=dict(
                        color=color,
                        width=1,
                        ),
                    marker=dict(
                        color=color,
                        line=dict(
                            color='rgb(0, 0, 0)',
                            width = 0.3,
                            ),
                        size=8,
                        ),
                    mode='lines+markers',
                    connectgaps=False,
                    name='{:d}'.format(int(dive)),
                    opacity=0.7,
                    ))
            AddCaseVacLimits(fig)
            figs['phase_vac'] = fig
            fig_size['phase_vac'] = 'figWide'

        # First pump duration and seek pump time adjustments

        # Its own try block, so a failure here does not also lose the case vacuum plot.

        try:

            first = None
            if df_pump is not None and len(df_pump) > 0 and 'time' in df_pump.columns:

                # The records are in time order within each dive
                first = df_pump[['dive', 'time']].apply(pd.to_numeric, errors = 'coerce')
                first = first[first['dive'].notna()].groupby('dive', sort = True)['time'].first()
                first = first.dropna()

            if first is not None and len(first) > 0:

                # Configured first descent pump duration of the dive's mission phase, as in
                # WriteTrajectoryPlots: unset configurations (MPS outside 0-9) are skipped, and a phase
                # whose cycle count is used up (MPC >= MNM<n>) drifts in the next phase MNS<n>.
                dft = {}
                df_mission = float_aggregate_data.get('mission')
                if df_mission is not None:
                    for _, mrow in df_mission.iterrows():
                        mps = pd.to_numeric(mrow.get('MPS'), errors = 'coerce')
                        if pd.notna(mps) and not 0 <= mps <= 9:
                            continue
                        if pd.notna(mps):
                            mnm, mns, mpc = (pd.to_numeric(mrow.get(k), errors = 'coerce')
                                             for k in ('MNM{:d}'.format(int(mps)), 'MNS{:d}'.format(int(mps)), 'MPC'))
                            if pd.notna(mnm) and pd.notna(mns) and pd.notna(mpc) and mpc >= mnm and 0 <= mns <= 9:
                                mps = mns
                        keys = (['DFT{:d}'.format(int(mps))] if pd.notna(mps) else []) + ['DFT0', 'DFT']
                        value = next((pd.to_numeric(mrow[k], errors = 'coerce') for k in keys
                                      if k in mrow and pd.notna(pd.to_numeric(mrow[k], errors = 'coerce'))), None)
                        if value is not None and 0 < value < 65535:
                            dft[int(mrow['dive'])] = float(value)
                # Only the dives whose mission configuration was transmitted: without it the
                # configured value is unknown (the float may also change DFT itself), so the line
                # is broken there instead of carrying the last value forward. Each value is a
                # step across its own bar (dive - 0.5 to dive + 0.5), so a lone dive still shows.
                dft_x, dft_y, dft_d = [], [], []
                for dive in sorted(dft):
                    if dft_x and dft_x[-1] is not None and dft_x[-1] != dive - 0.5:
                        dft_x.append(None)
                        dft_y.append(None)
                        dft_d.append(None)
                    dft_x += [dive - 0.5, dive + 0.5]
                    dft_y += [dft[dive], dft[dive]]
                    dft_d += [dive, dive]

                fig = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: First Pump Duration and Seek Adjustment'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            range=[-0.5, max(first.index.max(), 0) + 0.5],
                            ),
                        yaxis=dict(
                            title='First Pump [seconds]',
                            # Sized to the dives in the default x range
                            range=[0, 1.1 * np.nanmax(np.append(first[first.index >= 0].values, 1))],
                            ),
                        yaxis2=dict(
                            title='Seek Adjustment [seconds]',
                            overlaying='y',
                            side='right',
                            zeroline=True,
                            zerolinecolor='rgb(188,188,188)',
                            ),
                        bargap=0,
                        hoverlabel=hoverlabel,
                        hovermode='x',
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    )
                fig.add_trace(go.Bar(
                    x=first.index.values,
                    y=first.values,
                    hovertemplate='<br>'.join([
                        'Dive <b>%{x}</b>',
                        't = %{y:.0f} s (first pump)',
                        '<extra></extra>',
                        ]),
                    marker=dict(
                        color='rgb(220,220,220)',
                        line=dict(
                            color='rgb(188, 188, 188)',
                            width=0.5,
                            ),
                        ),
                    name='first pump',
                    ))
                if len(dft_x) > 0:
                    fig.add_trace(go.Scatter(
                        x=dft_x,
                        y=dft_y,
                        customdata=dft_d,
                        hovertemplate='Dive <b>%{customdata}</b><br>DFT = %{y:.0f} s<extra></extra>',
                        line=dict(
                            color='rgb(0,0,255)',
                            width=1.5,
                            dash='dash',
                            ),
                        connectgaps=False,
                        mode='lines',
                        name='DFT (configured)',
                        ))
                # Drift first, so the descent adjustments (more often nonzero) are drawn on top
                for sec, label, color in (('drift', 'drift seek adj.', 'rgb(255,0,0)'),
                                          ('descent', 'descent seek adj.', 'rgb(0,0,0)')):
                    col = sec + '.seek_pump_adj_s'
                    if df_eng is None or col not in df_eng.columns:
                        continue
                    adj = df_eng[['dive', col]].apply(pd.to_numeric, errors = 'coerce')
                    adj = adj[adj['dive'].notna()].groupby('dive')[col].last()
                    if adj.notna().sum() < 1:
                        continue
                    fig.add_trace(go.Scatter(
                        x=adj.index.values,
                        y=adj.values,
                        yaxis='y2',
                        hovertemplate='Dive <b>%{x}</b><br>' + label + ' = %{y:+.0f} s<extra></extra>',
                        line=dict(
                            color=color,
                            width=1.2,
                            ),
                        marker=dict(
                            color=color,
                            size=3,
                            ),
                        mode='lines+markers',
                        name=label,
                        ))
                figs['pump_first_duration'] = fig
                fig_size['pump_first_duration'] = 'figWideS'

        except Exception as exc:
            errstr = 'Failed to generate first pump duration plot for float {}'.format(float_id)
            if hasattr(args, 'halt') and args.halt:
                raise Exception(errstr)
            logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))

        # Write plot files

        for fig in figs.keys():

            fig_meta = WritePlotImageFiles(
                id_str = fig,
                figure = figs[fig],
                float_id = float_id,
                dpath_float = dpath_float,
                category = 'pump',
                size = fig_size[fig],
                ts_pos = [1.00, -0.06],
                showlegend = True,
                )
            if fig_meta is not None:
                figs_meta.append(fig_meta)

        # Cleanup

        if 'figs' in locals(): del figs
        if 'df_vac' in locals(): del df_vac
        gc.collect()

    except Exception as exc:
        errstr = 'Failed to generate engineering plots for float {}'.format(float_id)
        if hasattr(args, 'halt') and args.halt:
            raise Exception(errstr)
        logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))

    return figs_meta


def WriteSurfacePlots(float_id, float_aggregate_data, dpath_float, dives, max_dive):
    """Write the aggregate surface plots for one float; return their figure metadata.

    Takes the shared plot-group parameters (float_id, float_aggregate_data, dpath_float, dives,
    max_dive) and uses float_id, float_aggregate_data, dpath_float and dives.

    Plots the 'surface' data as surface_pres, surface_temp, surface_pres_avg, surface_temp_avg and
    surface_sample_count (category 'surface'). surface_pres_avg also shows the surface pressure
    offset correction of each dive where it is valid.

    Returns the list of figure metadata dicts from WritePlotImageFiles, empty if there is no
    'surface' data. A failure is logged and swallowed unless --halt-on-error (-H) is given.
    """
    
    figs_meta = []
    
    if not 'surface' in float_aggregate_data or len(float_aggregate_data['surface']) < 1:
        logger.warning('No surface data for float {}'.format(float_id))
    else:
    
        try: 
            
            # Create color range
            
            #colors = list(Color("#3333FF").range_to(Color("#FF3333"), len(dives)))
            #colors = [ 'rgb'+str(tuple([round(255*y) for y in x.rgb])) for x in colors]
            colors = [colorsys.hsv_to_rgb(x*.666/((len(dives)-1) or 1),.8,1) for x in range(len(dives))][::-1]
            colors = ['rgb'+str(tuple([round(255*y/5)*5 for y in x])) for x in colors]
            colors[len(dives)-1] = 'rgb(0,0,0)'
            
            # Preprocess data
                
            df_dives = float_aggregate_data['surface']

            df_dives.loc[
                (df_dives['pres'] <= -5 )|(df_dives['pres'] >= 600)|df_dives['pres'].isna(),
                ['pres', 'temp', 'dt_ref_delta_sec' ]] = np.nan
            df_dives.loc[
                (df_dives['temp'] <= -5 )|(df_dives['temp'] >= 40),
                ['temp']] = np.nan
            
            df_dives = df_dives[~df_dives['pres'].isna()]
            df_dives = df_dives[~df_dives['dt_ref_delta_sec'].isna()]
            df_dives = df_dives[df_dives['dt_ref_delta_sec'] < 30000]
            
            if len(df_dives) < 1:
                logger.warning('No usable surface data for float {}'.format(float_id))
                return figs_meta

            df_dives_gb = df_dives[["dive","pres","temp"]].groupby(['dive'])
            df_dives_gb_min = df_dives_gb.min()
            df_dives_gb_max = df_dives_gb.max()
            df_dives_gb_mean = df_dives_gb.mean()
            df_dives_gb_std = df_dives_gb.std()
            
            # Calculate data ranges
            
            rng = dict(
                dt_ref_delta_sec = np.array([
                    0,
                    np.max(df_dives['dt_ref_delta_sec'][~df_dives['dt_ref_delta_sec'].isna()].values)
                    ]).astype(np.double),
                pres   = np.percentile(df_dives['pres'].values, [99, 1]).astype(np.double),
                temp   = RangePercentile(df_dives['temp'].values, [1, 99]),
                )
            rng['pres']   = np.round(rng['pres']   + [ 1.00,-1.00], 1)
            rng['temp']   = np.round(rng['temp']   + [-2.00, 2.00], 1) 
            
            # Generate figures 
            
            figs = dict(
                surface_pres = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Surface Pressure'.format(float_id)),
                        xaxis=dict(
                            title='Time [seconds]',
                            autorange=False,
                            range=rng['dt_ref_delta_sec']
                            ),
                        yaxis=dict(
                            title='Pressure [dBar]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['pres'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                surface_temp = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Surface Temperature'.format(float_id)),
                        xaxis=dict(
                            title='Time [seconds]',
                            autorange=False,
                            range=rng['dt_ref_delta_sec']
                            ),
                        yaxis=dict(
                            title='Temperature [°C]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['temp'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                surface_pres_avg = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Average Surface Pressure'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            # autorange=False,
                            # range=rng['dt_ref_delta_sec']
                            ),
                        yaxis=dict(
                            title='Pressure [dBar]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['pres'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        # legend=dict(
                        #     title='Dive',
                        #     # font=dict(size=10)
                        #     ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                surface_temp_avg = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: Average Surface Temperature'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            # autorange=False,
                            # range=rng['dt_ref_delta_sec']
                            ),
                        yaxis=dict(
                            title='Temperature [°C]',
                            # ticklabelposition='inside',
                            autorange=False,
                            range=rng['temp'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        # legend=dict(
                        #     title='Dive',
                        #     # font=dict(size=10)
                        #     ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                surface_sample_count = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title = dict(text='{}: No. Surface Samples'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            # autorange=False,
                            # range=rng['dt_ref_delta_min']
                            ),
                        yaxis=dict(
                            title='Samples',
                            # ticklabelposition='inside',
                            # autorange=False,
                            # range=rng['temp'],
                            ),
                        bargap=0,
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),

                )
            
            # Add traces to figures
            
            i=0
            for dive in dives:
                
                try: 
                    df_dive = df_dives[df_dives['dive'] == dive]
                    
                    if len(df_dive) < 1:
                        logger.debug('No surface data for float {}, dive {}'.format(float_id, dive))
                        i=i+1
                        continue
                    
                    if len(df_dive) == 1:
                        logger.debug('Only one surface point for float {}, dive {}'.format(float_id, dive))
                        i=i+1
                        continue
                    
                    figs['surface_pres'].add_trace(go.Scatter(
                        x=df_dive['dt_ref_delta_sec'],
                        y=df_dive['pres'],
                        customdata=np.stack((df_dive['dt_str'], HoverStr(df_dive['temp'], '{:.3f}')), -1),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>: Surface'.format(dive),
                            '%{customdata[0]|%Y-%m-%d %H:%M:%S}Z',
                            'Δt = %{x:.0f} s',
                            'p = %{y:.2f} dBar',
                            'T = %{customdata[1]} °C',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color=colors[i],
                            width=2 if dive == dives[-1] else 1.2,
                            ),
                        name='{}'.format(dive),
                        mode='lines'
                        ))
                    figs['surface_temp'].add_trace(go.Scatter(
                        x=df_dive['dt_ref_delta_sec'],
                        y=df_dive['temp'],
                        customdata=np.stack((df_dive['dt_str'], df_dive['pres'], df_dive['temp']), -1),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>: Surface'.format(dive),
                            '%{customdata[0]|%Y-%m-%d %H:%M:%S}Z',
                            'Δt = %{x:.0f} s',
                            'p = %{customdata[1]:.2f} dBar',
                            'T = %{y:.3f} °C',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color=colors[i],
                            width=2 if dive == dives[-1] else 1.2,
                            ),
                        name='{}'.format(dive),
                        mode='lines'
                        ))
                        
                except Exception as exc:
                    errstr = 'Failed to add traces to surface pump plots for float {}, dive {}'.format(float_id, dive)
                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                    
                i=i+1
                
            pre = 'surface_'  
            for x in [ 
                    ('pres', 
                    '<br>'.join([
                        'Dive <b>%{x}</b>: Surface',
                        'min = %{customdata[0]} dBar',
                        'mean = %{y:.2f} dBar',
                        'max = %{customdata[1]} dBar',
                        'σ = %{customdata[2]} dBar',
                        '<extra></extra>',
                        ]),
                    ),
                    ('temp',
                    '<br>'.join([
                        'Dive <b>%{x}</b>: Surface',
                        'min = %{customdata[0]} °C',
                        'mean = %{y:.3f} °C',
                        'max = %{customdata[1]} °C',
                        'σ = %{customdata[2]} °C',
                        '<extra></extra>',
                        ])                                
                    ) ]:
                var = x[0]
                dive, min, mean, max, std = df_dives_gb_mean.index.values, df_dives_gb_min[var], df_dives_gb_mean[var], df_dives_gb_max[var], df_dives_gb_std[var]
                hovertemplate = x[1]
                
                figs[pre+var+'_avg'].add_trace(go.Scatter(
                    x = np.vstack((dive, dive, [np.nan]*len(dive))).flatten('F'),
                    y = np.vstack((min, max, [np.nan]*len(dive))).flatten('F'),
                    hoverinfo='none',
                    line=dict(
                        color='rgb(194,204,204)',
                        width=1.5,
                        ),
                    mode='lines',
                    name='min./max.'
                    )) 
                figs[pre+var+'_avg'].add_trace(go.Scatter(
                    x = np.vstack((dive, dive, [np.nan]*len(dive))).flatten('F'),
                    y = np.vstack((np.maximum(mean - std, min), np.minimum(mean + std, max), [np.nan]*len(dive))).flatten('F'),
                    hoverinfo='none',
                    line=dict(
                        color='rgb(123,123,123)',
                        width=1.5,
                        ),                                
                    mode='lines',
                    name='±1σ',
                    ))   
                figs[pre+var+'_avg'].add_trace(go.Scatter(
                    x=dive,
                    y=mean,
                    # min, max and σ preformatted: '-' where NaN (σ of a single sample)
                    customdata=np.stack([HoverStr(v, '{:.2f}' if var == 'pres' else '{:.3f}')
                                         for v in (min, max, std)], -1),
                    hovertemplate=hovertemplate,
                    line=dict(
                        color='rgb(0,0,0)',
                        width=1.2,
                        ), 
                    mode='lines',
                    name='mean',
                    ))

            # Surface pressure offset correction, for the dives where it is valid

            if 'pres_corr' in df_dives.columns:
                pres_corr = df_dives.groupby('dive')['pres_corr'].first().astype(float)
                if pres_corr.notna().any():
                    # Leave a gap at dives without a valid correction.
                    pres_corr = pres_corr.reindex(range(int(pres_corr.index.min()), int(pres_corr.index.max()) + 1))
                    figs['surface_pres_avg'].add_trace(go.Scatter(
                        x=pres_corr.index.values,
                        y=pres_corr.values,
                        hovertemplate='<br>'.join([
                            'Dive <b>%{x}</b>',
                            'correction = %{y:.2f} dBar',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color='rgb(0,0,255)',
                            width=1.5,
                            dash='dash',
                            ),
                        marker=dict(
                            color='rgb(0,0,255)',
                            size=4,
                            ),
                        mode='lines+markers',
                        name='pres. correction',
                        ))

            figs['surface_sample_count'].add_trace(go.Bar(
                x=df_dives_gb.count().index.values,
                y=df_dives_gb.count()['pres'],
                hovertemplate='<br>'.join([
                    'Dive <b>%{x}</b>: Surface',
                    '%{y:.0f} samples',
                    '<extra></extra>',
                    ]),
                marker=dict(
                    color='rgb(220,220,220)',
                    line=dict(
                        color='rgb(188, 188, 188)',
                        width=0.5,
                        ),
                    ),
                showlegend=False,
                ))                         
            
            # Write plot files
            
            fig_size = dict(
                surface_temp_avg = 'fig2',
                surface_pres_avg = 'fig2',
                surface_sample_count = 'figWideXS'
                )
            
            if not np.isfinite(rng['temp']).all():
                DropFigures(figs, [k for k in figs if 'temp' in k], 'No surface temperature', float_id)
            for fig in list(figs.keys()):
                
                fig_meta = WritePlotImageFiles(
                    id_str = fig, 
                    figure = figs[fig], 
                    float_id = float_id,
                    dpath_float = dpath_float,
                    category = 'surface',
                    # wide = False,
                    size = fig_size[fig] if fig in fig_size.keys() else 'fig',
                    ts_pos = [1.00, -0.06],
                    showlegend = True,
                    )
                if fig_meta is not None:
                    figs_meta.append(fig_meta)
                
            # Cleanup
            
            if 'i' in locals(): del i
            if 'fig' in locals(): del fig
            if 'fig_meta' in locals(): del fig_meta
            if 'fig_size' in locals(): del fig_size
            if 'figs' in locals(): del figs
            if 'dive' in locals(): del dive
            if 'colors' in locals(): del colors
            if 'df_dive' in locals(): del df_dive
            if 'df_dives' in locals(): del df_dives
            if 'rng' in locals(): del rng
            gc.collect()
            
        except Exception as exc:
            errstr = 'Failed to generate surface plots for float {}'.format(float_id)
            if hasattr(args, 'halt') and args.halt:
                raise Exception(errstr)
            logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
    
    return figs_meta


# Colors of the SBD data size plot, by message type (the ids of the listing's SBT lines). Related
# types share a hue: binned profile blues, high-resolution profile purples, drift teals, time
# series greens, waves oranges, mission configuration pinks, engineering grays.
SBD_TYPE_COLORS = {
    '0x00-0x05': 'rgb(40,40,40)',
    '0x10-0x1F': 'rgb(8,48,107)',
    '0x20-0x2F': 'rgb(33,113,181)',
    '0x20-aux':  'rgb(107,174,214)',
    '0x30-0x3F': 'rgb(158,202,225)',
    '0x40-0x4F': 'rgb(35,139,69)',
    '0x50-0x5F': 'rgb(116,196,118)',
    '0x60-0x6F': 'rgb(140,81,10)',
    '0x78-0x7F': 'rgb(1,102,94)',
    '0x80-0x8F': 'rgb(161,217,155)',
    '0x90-0x97': 'rgb(63,0,125)',
    '0x98-0x9F': 'rgb(53,151,143)',
    '0xA0-0xA7': 'rgb(106,81,163)',
    '0xA8-0xAF': 'rgb(128,205,193)',
    '0xB0-0xB7': 'rgb(158,154,200)',
    '0xB8-0xBF': 'rgb(199,234,229)',
    '0xC1':      'rgb(230,85,13)',
    '0xC2':      'rgb(191,129,45)',
    '0xC3':      'rgb(253,174,107)',
    '0xC5':      'rgb(223,194,125)',
    '0xCA':      'rgb(254,217,118)',
    '0xD0-0xD7': 'rgb(197,27,125)',
    '0xDC':      'rgb(66,146,198)',
    '0xDE':      'rgb(241,182,218)',
    '0xE0':      'rgb(37,37,37)',
    '0xE2':      'rgb(64,64,64)',
    '0xE3':      'rgb(203,24,29)',
    '0xE5':      'rgb(82,82,82)',
    '0xE6':      'rgb(239,59,44)',
    '0xE7':      'rgb(99,99,99)',
    '0xE8':      'rgb(130,130,130)',
    '0xE9':      'rgb(150,150,150)',
    '0xEA':      'rgb(170,170,170)',
    '0xEB':      'rgb(115,115,115)',
    '0xEC':      'rgb(189,189,189)',
    '0xF0':      'rgb(165,15,21)',
    '0xF1':      'rgb(252,146,114)',
    '0xFF':      'rgb(102,37,6)',
    'frame':     'rgb(217,217,217)',
    'unparsed':  'rgb(255,0,255)',
    }

def SbdDataSizeTraces(df_sbd_type, sbd_size_by_dive):
    """Return the stacked bar traces of the SBD data size plot: one per message type, bottom up.

    df_sbd_type is the float's 'sbd_type' aggregate (the listing's SBT lines), or None; types are
    stacked in ID order, then 'frame' and 'unparsed'. sbd_size_by_dive is the sum of the SBD
    message sizes per dive (index: dive). Where it exceeds a dive's SBT total, the difference is
    shown as 'retransmitted' (SBT counts identical packets once). Dives without SBT lines (listed
    before build 3352) get a single 'not broken down' bar of their whole size.
    """

    traces = []
    sbt_total = pd.Series(dtype=float)
    if df_sbd_type is not None and len(df_sbd_type) > 0:
        df = df_sbd_type
        sbt_total = df.groupby('dive')['size_b'].sum()
        order = sorted(df['ids'].unique(), key=lambda s: (s in ('frame', 'unparsed'), s == 'unparsed', s))
        fallback = iter(['rgb(255,127,0)', 'rgb(106,61,154)', 'rgb(177,89,40)', 'rgb(51,160,44)'] * 10)
        for ids in order:
            d = df[df['ids'] == ids].groupby('dive').agg(
                size_b=('size_b', 'sum'), nblob=('nblob', 'sum'), name=('name', 'first'))
            name = d['name'].iloc[0]
            label = ids if ids in ('frame', 'unparsed') else '{} {}'.format(ids, name)
            if ids == 'frame':
                label = 'frame (packet header and trailer)'
            traces.append(go.Bar(
                x=d.index.values,
                y=d['size_b'].values,
                customdata=d['nblob'].values,
                hovertemplate='%{y} bytes, %{customdata} ' + ('packets' if ids == 'frame' else 'blobs'),
                name=label,
                marker=dict(
                    color=SBD_TYPE_COLORS.get(ids) or next(fallback),
                    line=dict(color='rgb(255,255,255)', width=0.3),
                    ),
                ))

    total = sbd_size_by_dive.astype(float)
    broken = total.index.isin(sbt_total.index)
    retx = (total[broken] - sbt_total.reindex(total[broken].index)).clip(lower=0)
    retx = retx[retx > 0]
    if len(retx):
        traces.append(go.Bar(
            x=retx.index.values,
            y=retx.values,
            hovertemplate='%{y:.0f} bytes',
            name='retransmitted',
            marker=dict(color='rgb(252,187,161)', pattern=dict(shape='/'),
                        line=dict(color='rgb(255,255,255)', width=0.3)),
            ))
    rest = total[~broken]
    if len(rest):
        traces.append(go.Bar(
            x=rest.index.values,
            y=rest.values,
            hovertemplate='%{y:.0f} bytes',
            name='not broken down',
            marker=dict(color='rgb(220,220,220)', line=dict(color='rgb(188,188,188)', width=0.5)),
            ))
    if len(traces):
        # Invisible marker at the top of each bar: the dive total on its own line of the (x
        # unified) hover label. The top is the SBT total where it exceeds the message sizes.
        top = total.copy()
        top[broken] = np.maximum(total[broken], sbt_total.reindex(total[broken].index).fillna(0))
        traces.append(go.Scatter(
            x=top.index.values,
            y=top.values,
            mode='markers',
            marker=dict(size=0, opacity=0),
            hovertemplate='Total: <b>%{y:,.0f} bytes</b><extra></extra>',
            name='Total',
            showlegend=False,
            ))
    return traces

def FormatDataSize(size_b):
    """Return a data size in bytes as text: bytes below 10 kB, else kB below 10 MB, else MB."""
    if size_b < 9999.5:
        return '{:,.0f} B'.format(size_b)
    if size_b < 9999950:
        return '{:,.1f} kB'.format(size_b / 1000)
    return '{:,.2f} MB'.format(size_b / 1000000)

def ShareBarFigure(title, labels, values, colors, text, hover_value):
    """Return a figure of one horizontal bar stacked by part, each part's length its share (%) of
    the sum of values, in the given order and colors. text is each part's label inside the bar
    (left empty below 5%, always horizontal); hover_value is each part's value as hover text.
    Drawn wide and short (size figWideBar), in place of a pie."""
    total = float(sum(values))
    fig = go.Figure(layout=dict(
        showlegend=True,
        title=dict(text=title),
        barmode='stack',
        bargap=0.25,
        xaxis=dict(title='Share [%]', range=[0, 100], ticksuffix='%'),
        uniformtext=dict(minsize=11, mode='hide'),   # hide labels that would have to shrink
        yaxis=dict(visible=False),
        hoverlabel=dict(font=dict(family='Consolas, monospace', size=14)),
        legend=dict(orientation='h', yanchor='top', y=-0.45, xanchor='left', x=0, traceorder='normal'),
        plot_bgcolor='white',
        margin=dict(l=10, r=10, b=20, t=70, pad=4),
        ))
    for label, v, color, t, hv in zip(labels, values, colors, text, hover_value):
        pct = 100 * v / total if total else 0.0
        fig.add_trace(go.Bar(
            x=[pct], y=[''], orientation='h', name=label,
            text=[t if pct >= 5 else ''], textposition='inside', insidetextanchor='middle',
            textangle=0,
            hovertemplate='{}<br>{} ({:.1f}%)<extra></extra>'.format(label, hv, pct),
            marker=dict(color=color, line=dict(color='rgb(255,255,255)', width=0.5)),
            ))
    return fig

def SbdDataTypeBar(float_id, df_sbd_type, sbd_size_by_dive):
    """Return a one-row horizontal stacked bar (ShareBarFigure) of the float's total SBD data by
    message type, or None without SBT data.

    Sums the 'sbd_type' aggregate (the listing's SBT lines) over every dive with a positive dive
    number that has them, one part per type, colored as in the SBD data size plot
    (SBD_TYPE_COLORS). sbd_size_by_dive is the sum of the SBD message sizes per dive; where it
    exceeds a dive's SBT total, the difference is added as a 'retransmitted' part. The startup
    dives (negative numbers) and dives without SBT lines are left out (dive 0 is included); the title gives
    the number of dives and their range. Parts of at least 5% are labeled with the type and data
    size (FormatDataSize), so the small image (without legend) can be read.
    """

    if df_sbd_type is None or len(df_sbd_type) < 1:
        return None
    df = df_sbd_type[df_sbd_type['dive'] >= 0]
    if len(df) < 1:
        return None
    by_type = df.groupby('ids').agg(size_b=('size_b', 'sum'), name=('name', 'first'))
    order = sorted(by_type.index, key=lambda s: (s in ('frame', 'unparsed'), s == 'unparsed', s))
    by_type = by_type.loc[order]
    labels = [ 'frame (packet header and trailer)' if ids == 'frame' else ids if ids == 'unparsed'
               else '{} {}'.format(ids, by_type.at[ids, 'name']) for ids in order ]
    values = list(by_type['size_b'].astype(float))
    colors = [ SBD_TYPE_COLORS.get(ids, 'rgb(255,127,0)') for ids in order ]
    short = list(order)

    sbt_total = df.groupby('dive')['size_b'].sum()
    sent = sbd_size_by_dive.astype(float).reindex(sbt_total.index)
    retx = float((sent - sbt_total).clip(lower=0).sum())
    if retx > 0:
        labels.append('retransmitted')
        values.append(retx)
        colors.append('rgb(252,187,161)')
        short.append('retx')

    total = sum(values)
    text = [ '{}<br>{}'.format(s, FormatDataSize(v)) for s, v in zip(short, values) ]
    dives = sbt_total.index
    return ShareBarFigure(
        '{}: SBD Data by Message Type<br><sup>{:,.0f} bytes in {} dives ({}–{})</sup>'.format(
            float_id, total, len(dives), int(dives.min()), int(dives.max())),
        labels, values, colors, text,
        [ '{:,.0f} bytes'.format(v) for v in values ])

def WriteSatcomPlots(float_id, float_aggregate_data, dpath_float, dives, max_dive):
    """Write the Iridium and GPS plots for one float; return their figure metadata.

    Takes the shared plot-group parameters (float_id, float_aggregate_data, dpath_float, dives,
    max_dive) and uses float_id, float_aggregate_data, dpath_float and dives.

    Plots the 'sbd', 'sbd_type', 'sbd_session' (empty uploads and failed transfers, as markers on
    satcom), 'gps', 'iridium_position' and 'summary' data as satcom, satcom_gps_ttf,
    satcom_gps_cno, satcom_gps_nsat, satcom_gps_hdop, satcom_gps_fix_cep, satcom_sbd_count,
    satcom_sbd_data_size (stacked by message type), satcom_sbd_data_type (one-row stacked bar of
    the total by message type; only with SBT data), satcom_sbd_data_size_avg and satcom_iridium_fix_cep_avg
    (category 'satcom').

    Returns the list of figure metadata dicts from WritePlotImageFiles, empty if there is no 'sbd'
    and no 'gps' data. A failure is logged and swallowed unless --halt-on-error (-H) is given.
    """
    
    figs_meta = []
    
    if (not 'sbd' in float_aggregate_data or len(float_aggregate_data['sbd']) < 1) and (not 'gps' in float_aggregate_data or len(float_aggregate_data['gps']) < 1):
        logger.warning('No satcom data for float {}'.format(float_id))
    else: 
    
        try: 
        
            # Preprocess data
            
            df_sbd = float_aggregate_data['sbd']
            df_gps = ValidGps(float_aggregate_data['gps'])
            df_iri = float_aggregate_data['iridium_position']
            
            # df_sbd = df_sbd[df_sbd['dive'] >= 0]
            # df_gps = df_gps[df_gps['dive'] >= 0]
            
            df_iri = df_iri[~df_iri['dive'].isna()]
            
            df_sbd_gb = df_sbd[['dive','size_b','cep_km']].groupby(['dive'])
            df_sbd_gb_min = df_sbd_gb.min()
            df_sbd_gb_max = df_sbd_gb.max()
            df_sbd_gb_mean = df_sbd_gb.mean()
            df_sbd_gb_std = df_sbd_gb.std()
            df_sbd_gb_sum = df_sbd_gb.sum()
            
            df_gps_gb = df_gps[['dive','cep_km']].groupby(['dive'])
            # df_gps_gb_min = df_gps_gb.min()
            # df_gps_gb_max = df_gps_gb.max()
            # df_gps_gb_mean = df_gps_gb.mean()
            # df_gps_gb_std = df_gps_gb.std()
            # df_gps_gb_sum = df_gps_gb.sum()

            df_gps.loc[
               (df_gps['snr_min'] == 255)|(df_gps['snr_avg'] == 0)|(df_gps['snr_max'] == 0),
               ['snr_min','snr_avg','snr_max', ]] = np.nan                        

            df_gps.loc[
               (df_gps['snr_min'] == 0),
               ['snr_min',]] = np.nan

            # Floats whose GPS reports only zero carrier-to-noise ratios in the fixes the CNO plot
            # shows (idx 0-2; startup fixes, idx 5, often have them) get no CNO plot; the float
            # page shows position_all in its place
            no_cno = not df_gps.loc[df_gps['idx'].isin([0, 1, 2]), ['snr_min', 'snr_avg', 'snr_max']].notna().any().any()


            # Calculate ranges
           
            # rng = dict(
                # time = np.array([
                    # DateTime().dt_from_epoch(
                        # np.min([
                            # np.min(df_sbd['dt_epoch'][df_sbd['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)].values) if len(df_sbd['dt_epoch'][df_sbd['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)]) else 9999999999,
                            # np.min(df_gps['dt_epoch'][df_gps['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)].values) if len(df_gps['dt_epoch'][df_gps['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)]) else 9999999999,
                            # ]) - 86400*5
                        # ).dt_str,
                    # DateTime().dt_from_epoch(
                        # np.max([
                            # np.max(df_sbd['dt_epoch'][df_sbd['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)].values) if len(df_sbd['dt_epoch'][df_sbd['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)]) else 0,
                            # np.max(df_gps['dt_epoch'][df_gps['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)].values) if len(df_gps['dt_epoch'][df_gps['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)]) else 0,
                            # ]) + 86400*5
                        # ).dt_str,
                    # ]),
                # dive = np.array([.5, dives[-1]+0.5])
                # ) 

            rng = dict(
                time = np.array([
                    np.min([
                        np.min(df_sbd['dt_epoch'][df_sbd['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)].values) if len(df_sbd['dt_epoch'][df_sbd['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)]) else 9999999999,
                        np.min(df_gps['dt_epoch'][df_gps['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)].values) if len(df_gps['dt_epoch'][df_gps['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)]) else 9999999999,
                        ]),
                    np.max([
                        np.max(df_sbd['dt_epoch'][df_sbd['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)].values) if len(df_sbd['dt_epoch'][df_sbd['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)]) else 0,
                        np.max(df_gps['dt_epoch'][df_gps['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)].values) if len(df_gps['dt_epoch'][df_gps['dt_epoch'] > (float_aggregate_data['summary']['startup']['sbd'].dt_epoch + 3600)]) else 0,
                        ]),
                    ]),
                dive = np.array([-0.5, dives[-1]+0.5])
                )                           
            
            rng['time'] = np.round(rng['time'] + [(rng['time'][1] - rng['time'][0]) * -0.03, (rng['time'][1] - rng['time'][0]) * +0.03] + [-21600, +21600])
            rng['time'] = [ DateTime().dt_from_epoch(x).dt_str for x in rng['time'] ] 
            # Fixed ranges of the GPS plots, from the fixes they show (idx 0-2); None: no data
            df_gps_shown = df_gps[df_gps['idx'].isin([0, 1, 2])]
            rng['ttf'] = PaddedRange(df_gps_shown['ttf_sec'], decimals=-1, zero=True)
            rng['cno'] = PaddedRange(df_gps_shown[['snr_min', 'snr_avg', 'snr_max']].values.ravel(), decimals=0)
            rng['gps_cep'] = PaddedRange(df_gps_shown['cep_km'] * 1000, decimals=0, zero=True)
            
            
            # Generate Figures
            
            figs = dict(
                satcom = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Satcom'.format(float_id)),
                        xaxis=dict(
                            title='',
                            autorange=False,
                            range=rng['time']
                            ),
                        yaxis=dict(
                            title='',
                            autorange=False,
                            range=[ 
                                dateutil.parser.parse('2021-02-11 23:00:00'),
                                dateutil.parser.parse('2021-02-13 01:00:00'),
                                ],
                            type='date',
                            tickformat='%H:%M',
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            # title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                satcom_gps_ttf = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: GPS Time to Fix (TTF)'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            autorange=False,
                            range=rng['dive']
                            ),
                        yaxis=dict(
                            title='TTF [seconds]',
                            **FixedRange(rng['ttf']),
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        legend=dict(
                            # title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                satcom_gps_cno = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: GPS Carrier-to-Noise (CNO) Ratio'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            autorange=False,
                            range=rng['dive']
                            ),
                        yaxis=dict(
                            title='CNO [dBHz]',
                            **FixedRange(rng['cno']),
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        legend=dict(
                            # title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                 satcom_gps_nsat = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: GPS No. Satellites'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            autorange=False,
                            range=rng['dive']
                            ),
                        yaxis=dict(
                            title='Satellites',
                            autorange=False,
                            range=[ -1, (np.nanmax(df_gps['nsat'].values) if len(df_gps) else 0)+1 ],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        legend=dict(
                            # title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                 satcom_gps_hdop = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: GPS Horizontal Dilution of Precision'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            autorange=False,
                            range=rng['dive']
                            ),
                        yaxis=dict(
                            title='HDOP',
                            autorange=False,
                            range=[ 0, (np.nanmax(df_gps['hdop'].values) if len(df_gps) else 0)+1 ],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        legend=dict(
                            # title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                satcom_sbd_count = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: No. SBD Messages'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            autorange=False,
                            range=rng['dive']
                            ),
                        yaxis=dict(
                            title='Messages',
                            #autorange=False,
                            #range=[ 0, np.max(df_gps['hdop'].values)+1 ],
                            ),
                        bargap=0,
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        legend=dict(
                            # title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                satcom_sbd_data_size = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: SBD Data Size'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            autorange=False,
                            range=rng['dive']
                            ),
                        yaxis=dict(
                            title='Size [bytes]',
                            #autorange=False,
                            #range=[ 0, np.max(df_gps['hdop'].values)+1 ],
                            ),
                        bargap=0,
                        barmode='stack',
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=12,
                                ),
                            ),
                        hovermode='x unified',
                        legend=dict(
                            title='Message type',
                            traceorder='reversed',
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                satcom_sbd_data_size_avg = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: SBD Message Average Size'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            autorange=False,
                            range=rng['dive']
                            ),
                        yaxis=dict(
                            title='Size [bytes]',
                            autorange=False,
                            range=[ 0, 350 ],
                            ),
                        #bargap=0,
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        legend=dict(
                            # title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),  
                satcom_iridium_fix_cep_avg = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Iridium Fix Uncertainty'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            autorange=False,
                            range=rng['dive']
                            ),
                        yaxis=dict(
                            title='Uncertainty [km]',
                            autorange=False,
                            # range=[ 0, np.percentile(df_sbd['cep_km'].values, [99])[0]+100 ],
                            range=[ -0.5, 3.5 ],
                            type='log',
                            ),
                        #bargap=0,
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        legend=dict(
                            # title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),  
                satcom_gps_fix_cep = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: GPS Fix Uncertainty Estimate'.format(float_id)),
                        xaxis=dict(
                            title='Dive',
                            # autorange=False,
                            # range=rng['dt_ref_delta_sec']
                            ),
                        yaxis=dict(
                            title='Uncertainty [m]',
                            **FixedRange(rng['gps_cep']),
                            ),
                        #bargap=0,
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        legend=dict(
                            # title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),  
                )
            
            # Add traces to figures

            # Start of each surface phase, from the surface engineering message (surface.dt_start):
            # white circles of the Iridium markers' size, drawn first, in the background
            df_eng = float_aggregate_data.get('engineering_data')
            if isinstance(df_eng, pd.DataFrame) and len(df_eng) and 'surface.dt_start' in df_eng.columns:
                d = df_eng[['dive', 'surface.dt_start']].copy()
                d = d[d['surface.dt_start'].astype(str).str.match(r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d')]
                if len(d):
                    figs['satcom'].add_trace(go.Scatter(
                        x = d['surface.dt_start'],
                        y = [ dateutil.parser.parse('2021-02-12 '+x[11:19]) for x in d['surface.dt_start'].astype(str).values ],
                        customdata = d['dive'],
                        hovertemplate='<br>'.join([
                            'Dive <b>%{customdata}</b>: surface start',
                            '%{x|%Y-%m-%d %H:%M:%S}Z',
                            '<extra></extra>',
                            ]),
                        name='Surface start',
                        marker=dict(
                            color='rgb(255,255,255)',
                            line=dict(
                                color='rgb(0,0,0)',
                                width=0.5,
                                ),
                            size=16,
                            ),
                        mode='markers',
                        ))

            # Iridium sessions without SBD data, in the fmtps colors: empty uploads yellow and
            # failed transfers red, drawn before the messages with data, at the other Iridium
            # markers' size
            df_ses = float_aggregate_data.get('sbd_session')
            if isinstance(df_ses, pd.DataFrame) and len(df_ses):
                for kind, label, color, size in (('empty', 'Iridium empty', 'rgba(255,220,0,0.8)', 16),
                                                 ('failed', 'Iridium failed', 'rgba(255,69,69,0.7)', 16)):
                    d = df_ses[df_ses['kind'] == kind]
                    if len(d) < 1:
                        continue
                    figs['satcom'].add_trace(go.Scatter(
                        x = d['dt_str'],
                        y = [ dateutil.parser.parse('2021-02-12 '+x[11:19]) for x in d['dt_str'].values ],
                        customdata=np.stack(
                            (
                                d['dive'],
                                d['momsn'],
                                d['status'],
                                d['status_text'],
                                d['lat'],
                                d['lon'],
                                HoverStr(d['cep_km'], '{:.0f}'),
                                ),
                            -1
                            ),
                        hovertemplate='<br>'.join([
                            'Dive <b>%{customdata[0]}</b>: ' + label,
                            '%{x|%Y-%m-%d %H:%M:%S}Z',
                            '%{customdata[4]:.3f}°N %{customdata[5]:.3f}°E ± %{customdata[6]} km',
                            'MOMSN = %{customdata[1]}',
                            'status = %{customdata[2]} (%{customdata[3]})',
                            '<extra></extra>',
                            ]),
                        name=label,
                        marker=dict(
                            color=color,
                            line=dict(
                                color='rgb(0,0,0)',
                                width=0.5,
                                ),
                            size=size,
                            ),
                        mode='markers',
                        ))

            figs['satcom'].add_trace(go.Scatter(
                x = df_sbd['dt_str'][df_sbd['mtmsn'] == 0],
                y = [ dateutil.parser.parse('2021-02-12 '+x[11:19]) for x in df_sbd['dt_str'][df_sbd['mtmsn'] == 0].values ],
                customdata=np.stack(
                    (
                        df_sbd['dive'][df_sbd['mtmsn'] == 0],
                        df_sbd['momsn'][df_sbd['mtmsn'] == 0],
                        df_sbd['pid'][df_sbd['mtmsn'] == 0],
                        df_sbd['size_b'][df_sbd['mtmsn'] == 0],
                        df_sbd['lat'][df_sbd['mtmsn'] == 0],
                        df_sbd['lon'][df_sbd['mtmsn'] == 0],
                        HoverStr(df_sbd['cep_km'][df_sbd['mtmsn'] == 0], '{:.0f}'),
                        ), 
                    -1
                    ),
                hovertemplate='<br>'.join([
                    'Dive <b>%{customdata[0]}</b>',
                    '%{x|%Y-%m-%d %H:%M:%S}Z',
                    '%{customdata[4]:.3f}°N %{customdata[5]:.3f}°E ± %{customdata[6]} km',
                    'MOMSN = %{customdata[1]}',
                    'PID = %{customdata[2]}',
                    'size = %{customdata[3]} bytes',
                    '<extra></extra>',
                    ]),
                name='Iridium TX',
                marker=dict(
                    # purple, as in fmtps: red marks the failed transfers
                    color='rgba(160,69,220,0.7)',
                    line=dict(
                        color='rgb(0,0,0)',
                        width=0.5,
                        ),
                    size=16,
                    ),
                mode='markers',
                # opacity=0.5,
                ))
            figs['satcom'].add_trace(go.Scatter(
                x = df_sbd['dt_str'][df_sbd['mtmsn'] != 0],
                y = [ dateutil.parser.parse('2021-02-12 '+x[11:19]) for x in df_sbd['dt_str'][df_sbd['mtmsn'] != 0].values ],
                customdata=np.stack(
                    (
                        df_sbd['dive'][df_sbd['mtmsn'] != 0],
                        df_sbd['momsn'][df_sbd['mtmsn'] != 0],
                        df_sbd['pid'][df_sbd['mtmsn'] != 0],
                        df_sbd['size_b'][df_sbd['mtmsn'] != 0],
                        df_sbd['lat'][df_sbd['mtmsn'] != 0],
                        df_sbd['lon'][df_sbd['mtmsn'] != 0],
                        HoverStr(df_sbd['cep_km'][df_sbd['mtmsn'] != 0], '{:.0f}'),
                        df_sbd['mtmsn'][df_sbd['mtmsn'] != 0],
                        ), 
                    -1
                    ),
                hovertemplate='<br>'.join([
                    'Dive <b>%{customdata[0]}</b>',
                    '%{x|%Y-%m-%d %H:%M:%S}Z',
                    '%{customdata[4]:.3f}°N %{customdata[5]:.3f}°E ± %{customdata[6]} km',
                    'MOMSN = %{customdata[1]}',
                    'MTMSN = %{customdata[7]}',
                    'PID = %{customdata[2]}',
                    'size = %{customdata[3]} bytes',
                    '<extra></extra>',
                    ]),
                name='Iridium TX+RX',
                marker=dict(
                    color='rgba(69,69,255,0.7)',
                    line=dict(
                        color='rgb(0,0,0)',
                        width=0.5,
                        ),
                    size=16,
                    ),
                mode='markers',
                # opacity=0.5,
                ))
            figs['satcom'].add_trace(go.Scatter(
                x = df_gps['dt_str'],
                y = [ dateutil.parser.parse('2021-02-12 '+x[11:19]) for x in df_gps['dt_str'].values ],
                customdata=np.stack(
                    (
                        df_gps['dive'],
                        df_gps['lat'],
                        df_gps['lon'],
                        HoverStr(df_gps['ttf_sec'], '{:.0f}'),
                        df_gps['nsat'],
                        df_gps['hdop'],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps['snr_min'] ],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps['snr_avg'] ],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps['snr_max'] ],
                        ), 
                    -1
                    ),
                hovertemplate='<br>'.join([
                    'Dive <b>%{customdata[0]}</b>',
                    '%{x|%Y-%m-%d %H:%M}Z',
                    '%{customdata[1]:.4f}°N %{customdata[2]:.4f}°E',
                    'TTF = %{customdata[3]} s',
                    'no. sat = %{customdata[4]}',
                    'HDOP = %{customdata[5]:.1f}',
                    'CNO min. = %{customdata[6]} dBHz',
                    'CNO mean = %{customdata[7]} dBHz',
                    'CNO max. = %{customdata[8]} dBHz',
                    '<extra></extra>',
                    ]),
                name='GPS',
                marker=dict(
                    color='rgb(69,255,69)',
                    line=dict(
                        color='rgb(0,0,0)',
                        width=0.5,
                        ),
                    size=8,
                    ),
                mode='markers',
                # opacity=0.7,
                ))
                
            # add traces -- satcom ttf 
                
            idx = df_gps['idx'] == 1   
            figs['satcom_gps_ttf'].add_trace(go.Scatter(
                x = df_gps[idx]['dive'].values - 0.25,
                y = df_gps[idx]['ttf_sec'],
                customdata=np.stack(
                    (
                        df_gps[idx]['dt_str'],
                        df_gps[idx]['nsat'],
                        df_gps[idx]['hdop'],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_min'] ],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_avg'] ],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_max'] ],
                        ), 
                    -1
                    ),
                hovertemplate='<br>'.join([
                    'Dive <b>%{x:.0f}</b>',
                    '%{customdata[0]|%Y-%m-%d %H:%M}Z',
                    'TTF = %{y:.0f} s',
                    'no. sat = %{customdata[1]}',
                    'HDOP = %{customdata[2]:.1f}',
                    'CNO min. = %{customdata[3]} dBHz',
                    'CNO mean = %{customdata[4]} dBHz',
                    'CNO max. = %{customdata[5]} dBHz',
                    '<extra></extra>',
                    ]),
                name='before descent',
                marker=dict(
                    color='rgba(255,69,69,0.7)',
                    line=dict(
                        color='rgb(0,0,0)',
                        width=0.5,
                        ),
                    size=8,
                    symbol='x',
                    ),
                mode='markers',
                # opacity=0.7,
                ))
            idx = (df_gps['idx'] == 0) | (df_gps['idx'] == 2)   
            figs['satcom_gps_ttf'].add_trace(go.Scatter(
                x = df_gps[idx]['dive']+0.25,
                y = df_gps[idx]['ttf_sec'],
                customdata=np.stack(
                    (
                        df_gps[idx]['dt_str'],
                        df_gps[idx]['nsat'],
                        df_gps[idx]['hdop'],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_min'] ],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_avg'] ],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_max'] ],
                        ), 
                    -1
                    ),
                hovertemplate='<br>'.join([
                    'Dive <b>%{x:.0f}</b>',
                    '%{customdata[0]|%Y-%m-%d %H:%M}Z',
                    'TTF = %{y:.0f} s',
                    'no. sat = %{customdata[1]}',
                    'HDOP = %{customdata[2]:.1f}',
                    'CNO min. = %{customdata[3]} dBHz',
                    'CNO mean = %{customdata[4]} dBHz',
                    'CNO max. = %{customdata[5]} dBHz',
                    '<extra></extra>',
                    ]),
                name='after ascent',
                marker=dict(
                    color='rgba(69,69,255,0.7)',
                    line=dict(
                        color='rgb(0,0,0)',
                        width=0.5,
                        ),
                    size=8,
                    symbol='cross',
                    ),
                mode='markers',
                # opacity=0.7,
                ))
                
            # add traces -- satcom CNO 
                
            idx = df_gps['idx'] == 1
            figs['satcom_gps_cno'].add_trace(go.Scatter(
                x = df_gps[idx]['dive'] - 0.25,
                y = df_gps[idx]['snr_avg'],
                customdata=np.stack(
                    (
                        df_gps[idx]['dt_str'],
                        HoverStr(df_gps[idx]['ttf_sec'], '{:.0f}'),
                        df_gps[idx]['nsat'],
                        df_gps[idx]['hdop'],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_min'] ],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_max'] ],
                        ), 
                    -1
                    ),
                hovertemplate='<br>'.join([
                    'Dive <b>%{x:.0f}</b>',
                    '%{customdata[0]|%Y-%m-%d %H:%M}Z',
                    'TTF = %{customdata[1]} s',
                    'no. sat = %{customdata[2]}',
                    'HDOP = %{customdata[3]:.1f}',
                    'CNO max. = %{customdata[5]} dBHz',
                    'CNO mean = %{y} dBHz',
                    'CNO min. = %{customdata[4]} dBHz',
                    '<extra></extra>',
                    ]),
                name='before descent',
                marker=dict(
                    color='rgba(255,69,69,0.7)',
                    line=dict(
                        color='rgb(0,0,0)',
                        width=0.5,
                        ),
                    size=8,
                    symbol='x',
                    ),
                mode='markers',
                # opacity=0.7,
                ))
            figs['satcom_gps_cno'].add_trace(go.Scatter(
                # x = np.hstack((df_gps[idx]['dive'], np.nan, df_gps[idx]['dive'])),
                # y = np.hstack((df_gps[idx]['snr_min'], np.nan, df_gps[idx]['snr_max'])),
                x = np.vstack((df_gps[idx]['dive'], df_gps[idx]['dive'], df_gps[idx]['dive'], [np.nan]*len(df_gps[idx]))).flatten('F') - 0.25,
                y = np.vstack((df_gps[idx]['snr_min'], df_gps[idx]['snr_avg'], df_gps[idx]['snr_max'], [np.nan]*len(df_gps[idx]))).flatten('F'),
                hoverinfo='none',
                line=dict(
                    color='rgb(255,69,69)',
                    dash='dot',
                    width=0.5,
                    ),                        
                marker=dict(
                    line=dict(
                        color='rgb(255,69,69)',
                        width=1.0,
                        ),
                    size=6,
                    symbol='x-thin',
                ),
                mode='lines+markers',
                name='min./max.',
                # opacity=0.7,
                ))
            idx = (df_gps['idx'] == 0) | (df_gps['idx'] == 2)  
            figs['satcom_gps_cno'].add_trace(go.Scatter(
                x = df_gps[idx]['dive'] + 0.25,
                y = df_gps[idx]['snr_avg'],
                customdata=np.stack(
                    (
                        df_gps[idx]['dt_str'],
                        HoverStr(df_gps[idx]['ttf_sec'], '{:.0f}'),
                        df_gps[idx]['nsat'],
                        df_gps[idx]['hdop'],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_min'] ],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_max'] ],
                        ), 
                    -1
                    ),
                hovertemplate='<br>'.join([
                    'Dive <b>%{x:.0f}</b>',
                    '%{customdata[0]|%Y-%m-%d %H:%M}Z',
                    'TTF = %{customdata[1]} s',
                    'no. sat = %{customdata[2]}',
                    'HDOP = %{customdata[3]:.1f}',
                    'CNO max. = %{customdata[5]} dBHz',
                    'CNO mean = %{y} dBHz',
                    'CNO min. = %{customdata[4]} dBHz',
                    '<extra></extra>',
                    ]),
                marker=dict(
                    color='rgba(69,69,255,0.7)',
                    line=dict(
                        color='rgb(0,0,0)',
                        width=0.5,
                        ),
                    size=8,
                    symbol='cross',
                    ),
                mode='markers',
                name='after ascent',
                # opacity=0.7,
                ))
            figs['satcom_gps_cno'].add_trace(go.Scatter(
                # x = np.hstack((df_gps[idx]['dive'], np.nan, df_gps[idx]['dive'])),
                # y = np.hstack((df_gps[idx]['snr_min'], np.nan, df_gps[idx]['snr_max'])),
                x = np.vstack((df_gps[idx]['dive'], df_gps[idx]['dive'], df_gps[idx]['dive'], [np.nan]*len(df_gps[idx]))).flatten('F') + 0.25,
                y = np.vstack((df_gps[idx]['snr_min'], df_gps[idx]['snr_avg'], df_gps[idx]['snr_max'], [np.nan]*len(df_gps[idx]))).flatten('F'),
                hoverinfo='none',
                line=dict(
                    color='rgb(69,69,255)',
                    dash='dot',
                    width=0.5,
                    ),
                marker=dict(
                    line=dict(
                        color='rgb(69,69,255)',
                        width=1.0,
                        ),
                    size=6,
                    symbol='cross-thin',
                ),    
                mode='lines+markers',
                name='min./max.',
                # opacity=0.7,
                ))
                
            # add traces -- satcom nsat 
                
            idx = df_gps['idx'] == 1   
            figs['satcom_gps_nsat'].add_trace(go.Scatter(
                x = df_gps[idx]['dive'] - 0.25,
                y = df_gps[idx]['nsat'],
                customdata=np.stack(
                    (
                        df_gps[idx]['dt_str'],
                        HoverStr(df_gps[idx]['ttf_sec'], '{:.0f}'),
                        df_gps[idx]['hdop'],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_min'] ],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_avg'] ],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_max'] ],
                        ), 
                    -1
                    ),
                hovertemplate='<br>'.join([
                    'Dive <b>%{x:.0f}</b>',
                    '%{customdata[0]|%Y-%m-%d %H:%M}Z',
                    'TTF = %{customdata[1]} s',
                    'no. sat = %{y}',
                    'HDOP = %{customdata[2]:.1f}',
                    'CNO min. = %{customdata[3]} dBHz',
                    'CNO mean = %{customdata[4]} dBHz',
                    'CNO max. = %{customdata[5]} dBHz',
                    '<extra></extra>',
                    ]),
                name='before descent',
                marker=dict(
                    color='rgba(255,69,69,0.7)',
                    line=dict(
                        color='rgb(0,0,0)',
                        width=0.5,
                        ),
                    size=8,
                    symbol='x',
                    ),
                mode='markers',
                # opacity=0.7,
                ))
            idx = (df_gps['idx'] == 0) | (df_gps['idx'] == 2)    
            figs['satcom_gps_nsat'].add_trace(go.Scatter(
                x = df_gps[idx]['dive'] + 0.25,
                y = df_gps[idx]['nsat'],
                customdata=np.stack(
                    (
                        df_gps[idx]['dt_str'],
                        HoverStr(df_gps[idx]['ttf_sec'], '{:.0f}'),
                        df_gps[idx]['hdop'],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_min'] ],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_avg'] ],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_max'] ],
                        ), 
                    -1
                    ),
                hovertemplate='<br>'.join([
                    'Dive <b>%{x:.0f}</b>',
                    '%{customdata[0]|%Y-%m-%d %H:%M}Z',
                    'TTF = %{customdata[1]} s',
                    'no. sat = %{y}',
                    'HDOP = %{customdata[2]:.1f}',
                    'CNO min. = %{customdata[3]} dBHz',
                    'CNO mean = %{customdata[4]} dBHz',
                    'CNO max. = %{customdata[5]} dBHz',
                    '<extra></extra>',
                    ]),
                name='after ascent',
                marker=dict(
                    color='rgba(69,69,255,0.7)',
                    line=dict(
                        color='rgb(0,0,0)',
                        width=0.5,
                        ),
                    size=8,
                    symbol='cross',
                    ),
                mode='markers',
                # opacity=0.7,
                ))
                
            # add traces -- hdop
                
            idx = df_gps['idx'] == 1   
            figs['satcom_gps_hdop'].add_trace(go.Scatter(
                x = df_gps[idx]['dive'] - 0.25,
                y = df_gps[idx]['hdop'],
                customdata=np.stack(
                    (
                        df_gps[idx]['dt_str'],
                        HoverStr(df_gps[idx]['ttf_sec'], '{:.0f}'),
                        df_gps[idx]['nsat'],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_min'] ],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_avg'] ],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_max'] ],
                        ), 
                    -1
                    ),
                hovertemplate='<br>'.join([
                    'Dive <b>%{x:.0f}</b>',
                    '%{customdata[0]|%Y-%m-%d %H:%M}Z',
                    'TTF = %{customdata[1]} s',
                    'no. sat = %{customdata[2]}',
                    'HDOP = %{y:.1f}',
                    'CNO min. = %{customdata[3]} dBHz',
                    'CNO mean = %{customdata[4]} dBHz',
                    'CNO max. = %{customdata[5]} dBHz',
                    '<extra></extra>',
                    ]),
                name='before descent',
                marker=dict(
                    color='rgba(255,69,69,0.7)',
                    line=dict(
                        color='rgb(0,0,0)',
                        width=0.5,
                        ),
                    size=8,
                    symbol='x',
                    ),
                mode='markers',
                # opacity=0.7,
                ))
            idx = (df_gps['idx'] == 0) | (df_gps['idx'] == 2)   
            figs['satcom_gps_hdop'].add_trace(go.Scatter(
                x = df_gps[idx]['dive'] + 0.25,
                y = df_gps[idx]['hdop'],
                customdata=np.stack(
                    (
                        df_gps[idx]['dt_str'],
                        HoverStr(df_gps[idx]['ttf_sec'], '{:.0f}'),
                        df_gps[idx]['nsat'],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_min'] ],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_avg'] ],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_max'] ],
                        ), 
                    -1
                    ),
                hovertemplate='<br>'.join([
                    'Dive <b>%{x:.0f}</b>',
                    '%{customdata[0]|%Y-%m-%d %H:%M}Z',
                    'TTF = %{customdata[1]} s',
                    'no. sat = %{customdata[2]}',
                    'HDOP = %{y:.1f}',
                    'CNO min. = %{customdata[3]} dBHz',
                    'CNO mean = %{customdata[4]} dBHz',
                    'CNO max. = %{customdata[5]} dBHz',
                    '<extra></extra>',
                    ]),
                name='after ascent',
                marker=dict(
                    color='rgba(69,69,255,0.7)',
                    line=dict(
                        color='rgb(0,0,0)',
                        width=0.5,
                        ),
                    size=8,
                    symbol='cross',
                    ),
                mode='markers',
                # opacity=0.7,
                ))
                
            # add traces -- sbd message count
            
            figs['satcom_sbd_count'].add_trace(go.Bar(
                x = df_sbd_gb.count().index.values,
                y = df_sbd_gb.count()['size_b'],
                customdata=np.stack(
                    (
                        df_sbd_gb_sum['size_b'],
                       ), 
                    -1
                    ),
                hovertemplate='<br>'.join([
                    'Dive <b>%{x}</b>',
                    '%{y} SBD messages',
                    '%{customdata} bytes',
                    '<extra></extra>',
                    ]),
                marker=dict(
                    color='rgb(220,220,220)',
                    line=dict(
                        color='rgb(188, 188, 188)',
                        width=0.5,
                        ),
                    ),
                #mode='markers',
                showlegend=False,
                # opacity=0.7,
                ))
                
            # add traces -- sbd message size
            
            for trace in SbdDataSizeTraces(float_aggregate_data.get('sbd_type'), df_sbd_gb_sum['size_b']):
                figs['satcom_sbd_data_size'].add_trace(trace)

            # add one-row stacked bar -- total SBD data by message type

            bar = SbdDataTypeBar(float_id, float_aggregate_data.get('sbd_type'), df_sbd_gb_sum['size_b'])
            if bar is not None:
                figs['satcom_sbd_data_type'] = bar

                
            # figs['satcom_sbd_data_size_avg'].add_trace(go.Scatter(
                # x=df_sbd_gb_mean.index.values,
                # y=df_sbd_gb_mean['size_b'],
                # customdata=np.stack(
                    # (
                        # df_sbd_gb_min['size_b'], 
                        # df_sbd_gb_max['size_b'],
                        # df_sbd_gb_std['size_b'],
                        # ), 
                    # -1
                    # ),
                # hovertemplate='<br>'.join([
                    # 'Dive <b>%{x}</b>',
                    # 'min = %{customdata[0]:.0f} bytes',
                    # 'mean = %{y:.1f} bytes',
                    # 'max = %{customdata[1]:.0f} bytes',
                    # 'σ = %{customdata[2]:.1f} bytes',
                    # '<extra></extra>',
                    # ]),
                # line=dict(
                    # color='rgb(0,0,0)',
                    # width=1,
                    # ),
                # mode='lines',
                # name='mean',
                # ))
            # idx=df_sbd_gb.count()['size_b'] > 1
            # figs['satcom_sbd_data_size_avg'].add_trace(go.Scatter(
                # x=df_sbd_gb_mean[idx].index.tolist() + df_sbd_gb_mean[idx].index.tolist()[::-1],
                # y= [ x if x < 340 else 340 for x in (df_sbd_gb_mean[idx]['size_b'] + df_sbd_gb_std[idx]['size_b']) ]
                # + [ x if x > 0 else 0 for x in (df_sbd_gb_mean[idx]['size_b'] - df_sbd_gb_std[idx]['size_b']) ][::-1],
                # fill='toself',
                # fillcolor='rgba(80,80,80,0.2)',
                # hoverinfo='none',
                # line_color='rgba(255,255,255,0)',
                # name='±1σ'
                # ))
            # figs['satcom_sbd_data_size_avg'].add_trace(go.Scatter(
                # x=np.hstack((df_sbd_gb_mean.index, np.nan, df_sbd_gb_mean.index)),
                # y=np.hstack((df_sbd_gb_min['size_b'].values, np.nan, df_sbd_gb_max['size_b'].values)),
                # hoverinfo='none',
                # line=dict(
                    # color='rgb(123,123,123)',
                    # width=1.0,
                    # dash='dot',
                    # ),
                # mode='lines',
                # name='min./max.',
                # ))

            # add traces -- iridium fix cep
                
            
            # figs['satcom_iridium_fix_cep_avg'].add_trace(go.Scatter(
                # x=df_sbd_gb_mean.index.values,
                # y=df_sbd_gb_mean['cep_km'],
                # customdata=np.stack(
                    # (
                        # df_sbd_gb_min['cep_km'], 
                        # df_sbd_gb_max['cep_km'],
                        # df_sbd_gb_std['cep_km'],
                        # ), 
                    # -1
                    # ),
                # hovertemplate='<br>'.join([
                    # 'Dive <b>%{x}</b>',
                    # 'min = %{customdata[0]:.0f} km',
                    # 'mean = %{y:.1f} km',
                    # 'max = %{customdata[1]:.0f} km',
                    # 'σ = %{customdata[2]:.1f} km',
                    # '<extra></extra>',
                    # ]),
                # line=dict(
                    # color='rgb(0,0,0)',
                    # width=1,
                    # ),
                # mode='lines',
                # name='mean',
                # ))
            # figs['satcom_iridium_fix_cep_avg'].add_trace(go.Scatter(
                # x=df_sbd_gb_mean.index.tolist() + df_sbd_gb_mean.index.tolist()[::-1],
                # y= (df_sbd_gb_mean['cep_km'] + df_sbd_gb_std['cep_km']).tolist()
                # + [ x if x > 2 else 2 for x in (df_sbd_gb_mean['cep_km'] - df_sbd_gb_std['cep_km']).tolist()[::-1]],
                # fill='toself',
                # fillcolor='rgba(80,80,80,0.2)',
                # hoverinfo='none',
                # line_color='rgba(255,255,255,0)',
                # name='±1σ'
                # ))
            # figs['satcom_iridium_fix_cep_avg'].add_trace(go.Scatter(
                # x=np.hstack((df_sbd_gb_mean.index, np.nan, df_sbd_gb_mean.index)),
                # y=np.hstack((df_sbd_gb_min['cep_km'].values, np.nan, df_sbd_gb_max['cep_km'].values)),
                # hoverinfo='none',
                # line=dict(
                    # color='rgb(123,123,123)',
                    # width=1.0,
                    # dash='dot',
                    # ),
                # mode='lines',
                # name='min./max.',
                # ))                       



            # add traces -- gps fix cep
                
            idx = df_gps['idx'] == 1   
            figs['satcom_gps_fix_cep'].add_trace(go.Scatter(
                x = df_gps[idx]['dive'] - 0.25,
                y = df_gps[idx]['cep_km'] * 1000,
                customdata=np.stack(
                    (
                        df_gps[idx]['dt_str'],
                        HoverStr(df_gps[idx]['ttf_sec'], '{:.0f}'),
                        df_gps[idx]['nsat'],
                        df_gps[idx]['hdop'],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_min'] ],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_avg'] ],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_max'] ],
                        ), 
                    -1
                    ),
                hovertemplate='<br>'.join([
                    'Dive <b>%{x:.0f}</b>',
                    '%{customdata[0]|%Y-%m-%d %H:%M}Z',
                    'CEP = %{y:.0f} m',
                    'TTF = %{customdata[1]} s',
                    'no. sat = %{customdata[2]}',
                    'HDOP = %{customdata[3]:.1f}',
                    'CNO min. = %{customdata[4]} dBHz',
                    'CNO mean = %{customdata[5]} dBHz',
                    'CNO max. = %{customdata[6]} dBHz',
                    '<extra></extra>',
                    ]),
                name='before descent',
                marker=dict(
                    color='rgba(255,69,69,0.7)',
                    line=dict(
                        color='rgb(0,0,0)',
                        width=0.5,
                        ),
                    size=8,
                    symbol='x',
                    ),
                mode='markers',
                # opacity=0.7,
                ))
            idx = (df_gps['idx'] == 0) | (df_gps['idx'] == 2)     
            figs['satcom_gps_fix_cep'].add_trace(go.Scatter(
                x = df_gps[idx]['dive'] + 0.25,
                y = df_gps[idx]['cep_km'] * 1000,
                customdata=np.stack(
                    (
                        df_gps[idx]['dt_str'],
                        HoverStr(df_gps[idx]['ttf_sec'], '{:.0f}'),
                        df_gps[idx]['nsat'],
                        df_gps[idx]['hdop'],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_min'] ],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_avg'] ],
                        [ '-' if np.isnan(x) else str(x) for x in df_gps[idx]['snr_max'] ],
                        ), 
                    -1
                    ),
                hovertemplate='<br>'.join([
                    'Dive <b>%{x:.0f}</b>',
                    '%{customdata[0]|%Y-%m-%d %H:%M}Z',
                    'CEP = %{y:.0f} m',
                    'TTF = %{customdata[1]} s',
                    'no. sat = %{customdata[2]}',
                    'HDOP = %{customdata[3]:.1f}',
                    'CNO min. = %{customdata[4]} dBHz',
                    'CNO mean = %{customdata[5]} dBHz',
                    'CNO max. = %{customdata[6]} dBHz',
                    '<extra></extra>',
                    ]),
                name='after ascent',
                marker=dict(
                    color='rgba(69,69,255,0.7)',
                    line=dict(
                        color='rgb(0,0,0)',
                        width=0.5,
                        ),
                    size=8,
                    symbol='cross',
                    ),
                mode='markers',
                # opacity=0.7,
                ))                      
            
            # add traces to average figures
            
            pre = 'satcom_'   
            
            x = ('sbd_data_size', 
                '<br>'.join([
                    'Dive <b>%{x}</b>',
                    'min = %{customdata[0]:.0f} bytes',
                    'mean = %{y:.1f} bytes',
                    'max = %{customdata[1]:.0f} bytes',
                    'σ = %{customdata[2]:.1f} bytes',
                    '<extra></extra>',
                    ]))
            var = x[0]
            dive, min, mean, max, std = df_sbd_gb_mean.index.values, df_sbd_gb_min['size_b'], df_sbd_gb_mean['size_b'], df_sbd_gb_max['size_b'], df_sbd_gb_std['size_b']
            hovertemplate = x[1]
            
            figs[pre+var+'_avg'].add_trace(go.Scatter(
                x = np.vstack((dive, dive, [np.nan]*len(dive))).flatten('F'),
                y = np.vstack((min, max, [np.nan]*len(dive))).flatten('F'),
                hoverinfo='none',
                line=dict(
                    color='rgb(194,204,204)',
                    width=1.5,
                    ),
                mode='lines',
                name='min./max.'
                )) 
            figs[pre+var+'_avg'].add_trace(go.Scatter(
                x = np.vstack((dive, dive, [np.nan]*len(dive))).flatten('F'),
                y = np.vstack((np.maximum(mean - std, min), np.minimum(mean + std, max), [np.nan]*len(dive))).flatten('F'),
                hoverinfo='none',
                line=dict(
                    color='rgb(123,123,123)',
                    width=1.5,
                    ),                                
                mode='lines',
                name='±1σ',
                ))   
            figs[pre+var+'_avg'].add_trace(go.Scatter(
                x=dive,
                y=mean,
                customdata=np.stack((min, max, std), -1),
                hovertemplate=hovertemplate,
                line=dict(
                    color='rgb(0,0,0)',
                    width=1.2,
                    ), 
                mode='lines',
                name='mean',
                ))
                
       
            x = ('iridium_fix_cep',
                    '<br>'.join([
                    'Dive <b>%{x}</b>',
                    'min = %{customdata[0]:.0f} km',
                    'mean = %{y:.1f} km',
                    'max = %{customdata[1]:.0f} km',
                    'σ = %{customdata[2]:.1f} km',
                    '<extra></extra>',
                    ]))                           
            
            var = x[0]
            dive, min, mean, max, std = df_sbd_gb_mean.index.values, df_sbd_gb_min['cep_km'], df_sbd_gb_mean['cep_km'], df_sbd_gb_max['cep_km'], df_sbd_gb_std['cep_km']
            hovertemplate = x[1]
            
            figs[pre+var+'_avg'].add_trace(go.Scatter(
                x = np.vstack((dive, dive, [np.nan]*len(dive))).flatten('F'),
                y = np.vstack((min, max, [np.nan]*len(dive))).flatten('F'),
                hoverinfo='none',
                line=dict(
                    color='rgb(194,204,204)',
                    width=1.5,
                    ),
                mode='lines',
                name='min./max.'
                )) 
            figs[pre+var+'_avg'].add_trace(go.Scatter(
                x = np.vstack((dive, dive, [np.nan]*len(dive))).flatten('F'),
                y = np.vstack((np.maximum(mean - std, min), np.minimum(mean + std, max), [np.nan]*len(dive))).flatten('F'),
                hoverinfo='none',
                line=dict(
                    color='rgb(123,123,123)',
                    width=1.5,
                    ),                                
                mode='lines',
                name='±1σ',
                ))   
            figs[pre+var+'_avg'].add_trace(go.Scatter(
                x=dive,
                y=mean,
                customdata=np.stack((min, max, std), -1),
                hovertemplate=hovertemplate,
                line=dict(
                    color='rgb(0,0,0)',
                    width=1.2,
                    ), 
                mode='lines',
                name='mean',
                ))
            
            figs['satcom_iridium_fix_cep_avg'].add_trace(go.Scatter(
                x=df_iri['dive'],
                y=df_iri['cep_km'],
                customdata=df_iri['num_pos'],
                hovertemplate='<br>'.join([
                    'Dive <b>%{x}</b>',
                    'CEP = %{y:.2f} km',
                    'No. = %{customdata}',
                    '<extra></extra>',
                    ]),
                marker=dict(
                    line=dict(
                        color='rgb(0,0,255)',
                        width=1.0,
                        ),
                    size=6,
                    symbol='cross-thin',
                    ),
                mode='markers',
                name='composite',
                ))
            
            # Write plot files
            
            fig_size = dict(
                satcom           = 'figWideXL',
                satcom_sbd_count = 'figWideXS',
                satcom_sbd_data_size = 'figWideXS',
                satcom_sbd_data_type = 'figWideBar',
                )

            if no_cno:
                logger.debug('Float {}: all GPS carrier-to-noise ratios are 0, no satcom_gps_cno plot'.format(float_id))
                figs.pop('satcom_gps_cno', None)

            for fig in figs.keys():
                
                fig_meta = WritePlotImageFiles(
                    id_str = fig, 
                    figure = figs[fig], 
                    float_id = float_id,
                    dpath_float = dpath_float,
                    category = 'satcom',
                    # wide = True if fig == 'satcom' else False,
                    size = fig_size[fig] if fig in fig_size.keys() else 'fig2',
                    ts_pos = [1.00, -0.06],
                    showlegend = True,
                    )
                if fig_meta is not None:
                    figs_meta.append(fig_meta)
                    
            # Cleanup
            if 'fig' in locals(): del fig
            if 'fig_meta' in locals(): del fig_meta
            if 'fig_size' in locals(): del fig_size
            if 'idx' in locals(): del idx
            gc.collect()
        
        except Exception as exc:
            errstr = 'Failed to generate satcom plots for float {}'.format(float_id)
            if hasattr(args, 'halt') and args.halt:
                raise Exception(errstr)
            logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
    
    return figs_meta


def WaveGrid(df_wave_spectra):
    """Pivot the wave spectra (one row per dive and frequency) onto a frequency x time grid for the
    waterfall and mean-direction heatmaps.

    Plotly heatmaps given one row per point repeat the time string and the frequency in every
    cell, which made these pages 15-20 MB for floats with hundreds of dives. On a grid, x (the
    times) and y (the frequencies) are given once and z and the hover data are 2-D. Returns a dict:
      x       times as 'YYYY-MM-DD hh:mm:ss' strings (one per spectrum, sorted)
      y       frequencies [Hz] (sorted)
      dive, Szz, Szz_g, theta1   2-D float arrays [len(y), len(x)], NaN where a spectrum has no value
      cd      2-D hover data [len(y), len(x), 4] of short strings: dive, Szz (m^2/Hz, 2 decimals),
              Szz_g (g^2/Hz, 3 decimals), theta1 (degrees, 0 decimals); '-' where missing
    """
    df = df_wave_spectra[['dt_str', 'freq', 'dive', 'Szz', 'Szz_g', 'theta1']].copy()
    df['t'] = df['dt_str'].astype(str).str[0:10] + ' ' + df['dt_str'].astype(str).str[11:19]
    g = df.groupby(['freq', 't'])
    grid = { c: g[c].first().unstack('t').sort_index().sort_index(axis = 1) for c in ('dive', 'Szz', 'Szz_g', 'theta1') }
    x = list(grid['Szz'].columns.values)
    y = grid['Szz'].index.values.astype(np.double)
    out = dict(x = x, y = y)
    for c in grid:
        out[c] = grid[c].reindex(index = grid['Szz'].index, columns = grid['Szz'].columns).values.astype(np.double)
    fmt = lambda a, f: np.where(np.isfinite(a), np.vectorize(f.format, otypes = [object])(np.nan_to_num(a)), '-')
    out['cd'] = np.stack((fmt(out['dive'], '{:.0f}'), fmt(out['Szz'], '{:.2f}'),
                          fmt(out['Szz_g'], '{:.3f}'), fmt(out['theta1'], '{:.0f}')), -1)
    return out


def WriteWavePlots(float_id, float_aggregate_data, dpath_float, dives, max_dive):
    """Write the wave plots for one float; return their figure metadata.

    Takes the shared plot-group parameters (float_id, float_aggregate_data, dpath_float, dives,
    max_dive) and uses all of them (max_dive for the dive color scale).

    Plots the 'wave' and 'wave_spectra' data (with 'profile_position') as wave_mwm, wave_swh,
    wave_period, wave_direction_mean, the acceleration and displacement spectra
    wave_spectra_{accel,disp}_{Sxx,Syy,Szz} (log and _linear scales) and
    wave_spectra_{accel,disp}_Cxy_linear, and the waterfalls wave_waterfall_{accel,disp}_Szz (log
    and _linear) (category 'wave').

    Returns the list of figure metadata dicts from WritePlotImageFiles, empty if there is no 'wave'
    data (logged at debug level only). A failure is logged and swallowed unless --halt-on-error (-H)
    is given.
    """
    
    figs_meta = []
    
    if (not 'wave' in float_aggregate_data or len(float_aggregate_data['wave']) < 1):
        logger.debug('No wave data for float {}'.format(float_id))
    else: 
        try:  
        
            # Create color range
            
                                    
            colors = [colorsys.hsv_to_rgb(x*.666/(max_dive),.8,1) for x in range(max_dive+1)][::-1]
            colors = ['rgb'+str(tuple([round(255*y/5)*5 for y in x])) for x in colors]
            colors[-1] = 'rgb(0,0,0)'
        
            # Preprocess data
        
            df_wave = float_aggregate_data['wave']
            df_wave_spectra = float_aggregate_data['wave_spectra']
            df_profile_positions = float_aggregate_data['profile_position']
            
            df_wave = df_wave[(~df_wave['swh'].isna()) & (df_wave['dive'] >= 0)]
            
            df_wave_spectra = df_wave_spectra[(~df_wave_spectra['Szz'].isna()) & (df_wave_spectra['freq'] >= 0.03) & (df_wave_spectra['freq'] <= 1.25) & (df_wave_spectra['dive'] >= 0) ]
            # df_wave_spectra = df_wave_spectra[(~df_wave_spectra['Szz'].isna())  & (df_wave_spectra['dive'] > 0) ]
            df_wave_spectra.loc[
                (df_wave_spectra['Szz'] < 0.02),
                ['theta1']] = np.nan
            df_wave_spectra.loc[
                (df_wave_spectra['Sxx'] < 0.001),
                ['Sxx']] = 0.001
            df_wave_spectra.loc[
                (df_wave_spectra['Syy'] < 0.001),
                ['Syy']] = 0.001
            df_wave_spectra.loc[
                (df_wave_spectra['Szz'] < 0.001),
                ['Szz']] = 0.001
            df_wave_spectra.loc[
                (df_wave_spectra['Sxx_g'] < 0.0001),
                ['Sxx_g']] = 0.0001
            df_wave_spectra.loc[
                (df_wave_spectra['Syy_g'] < 0.0001),
                ['Syy_g']] = 0.0001
            df_wave_spectra.loc[
                (df_wave_spectra['Szz_g'] < 0.0001),
                ['Szz_g']] = 0.0001
            
            df_wave_spectra = pd.merge(df_wave_spectra, df_profile_positions, on=['dive'])
            
            df_wave = pd.merge(df_wave, df_profile_positions, on=['dive'])
            if len(df_wave_spectra) < 1 or len(df_wave) < 1:
                logger.warning('No usable wave spectra for float {}'.format(float_id))
                return figs_meta
            
            
            # Calculate Ranges
            
            rng = dict(
                freq       = np.array([0.03, 0.53]).astype(np.double),
                freq_g     = np.array([0.03, 0.53]).astype(np.double),
                period     = np.array([2, np.max(df_wave['period_peak'].values)]).astype(np.double),
                period_avg = np.array([2, np.max(df_wave['period_avg'].values)]).astype(np.double),
                swh        = np.array([0, np.max(df_wave['swh'].values)]).astype(np.double),
                Cxy        = np.array([0.00, np.max(np.abs(df_wave_spectra[~df_wave_spectra['Cxy'].isna()]['Cxy'].values))]).astype(np.double),
                Cxy_g      = np.array([0.00, np.max(np.abs(df_wave_spectra[~df_wave_spectra['Cxy_g'].isna()]['Cxy_g'].values))]).astype(np.double),
                Sxx        = np.array([0.01, np.max(df_wave_spectra[~df_wave_spectra['Sxx'].isna()]['Sxx'].values)]).astype(np.double),
                Sxx_g      = np.array([0.001, np.max(df_wave_spectra[~df_wave_spectra['Sxx_g'].isna()]['Sxx_g'].values)]).astype(np.double),
                Syy        = np.array([0.01, np.max(df_wave_spectra[~df_wave_spectra['Syy'].isna()]['Syy'].values)]).astype(np.double),
                Syy_g      = np.array([0.001, np.max(df_wave_spectra[~df_wave_spectra['Syy_g'].isna()]['Syy_g'].values)]).astype(np.double),
                Szz        = np.array([0.01, np.max(df_wave_spectra['Szz'].values)]).astype(np.double),
                Szz_g      = np.array([0.001, np.max(df_wave_spectra['Szz_g'].values)]).astype(np.double),
                # speed_cmps  = np.array([0, np.percentile(df_dives['speed_mps'].values, [100])[0]*100]).astype(np.double),
                time       = np.array([
                    df_profile_positions.iloc[0]['dt_epoch'], 
                    df_profile_positions.iloc[-1]['dt_epoch'],
                    ])
                
                )
            
            
                
            rng['Cxy'][0] = -rng['Cxy'][1] 
            rng['Cxy_g'][0] = -rng['Cxy_g'][1] 
            
            rng['Szz'][1] = np.max([rng['Szz'][1], 100])
            
            rng['time'] = np.round(rng['time'] + [(rng['time'][1] - rng['time'][0]) * -0.01, (rng['time'][1] - rng['time'][0]) * +0.01] + [-3600, +3600])
            rng['time'] = [ DateTime().dt_from_epoch(x).dt_str for x in rng['time'] ]     
                
            rng['swh']          = np.round(rng['swh']           + [ 0.00, 0.5], 0)
            rng['period']       = np.round(rng['period']        + [ 0.00, 0.5], 0)
            rng['period_avg']   = np.round(rng['period_avg']    + [ 0.00, 0.5], 0)

            # Generate Figures
            
            wg = WaveGrid(df_wave_spectra)        # heatmaps on a frequency x time grid

            figs = dict(
                wave_direction_mean = go.Figure(
                    data = go.Heatmap(
                        x=wg['x'],
                        y=wg['y'],
                        z=np.where(wg['theta1'] < 180, wg['theta1'] + 180, wg['theta1'] - 180).astype(np.float32),
                        zauto=False,
                        zmin=0,
                        zmax=360,
                        connectgaps=False,
                        colorbar=dict(
                            title=dict(
                                text='Mean Direction [°]',
                                side='top'
                                ), 
                            nticks=8,
                            tickvals=[0, 90, 180, 270, 360],
                            ticktext=['S', 'W', 'N', 'E', 'S'],
                            thickness=20,
                            orientation='h',
                            ),
                        colorscale=[
                            [0.00, "rgb(150,150,150)"], 
                            [0.01, "rgb(150,150,150)"], 
                            [0.125, "rgb(50,50,250)"], 
                            [0.375, "rgb(100,250,250)"], 
                            [0.500, "rgb(100,250,100)"],                                         
                            [0.625, "rgb(250,250,100)"], 
                            [0.875, "rgb(250,50,50)"], 
                            [0.99, "rgb(150,150,150)"], 
                            [1.00, "rgb(150,150,150)"], 
                            ],
                        customdata=wg['cd'],
                        hovertemplate='<br>'.join([
                            'Dive <b>%{customdata[0]}</b>',
                            '%{x|%Y-%m-%d %H:%M}Z',
                            'f = %{y:.3f} Hz',
                            'θ<sub>1</sub> = %{customdata[3]}°',
                            'Szz = %{customdata[1]} m<sup>2</sup> Hz<sup>−1</sup>',
                            '<extra></extra>',
                            ]),
                        ),
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Wave Mean Direction Spectra (Toward)'.format(float_id)),
                        xaxis=dict(
                            title='',
                            autorange=False,
                            range=rng['time']
                            ),
                        yaxis=dict(
                            title='Frequency [Hz]',
                            autorange=False,
                            range=rng['freq']
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                wave_mwm = go.Figure(
                    layout=dict(
                        showlegend = False,
                        title=dict(text='{}: Significant Wave Height, Average Period, and Average Direction (Toward)'.format(float_id)),
                        polar=dict(
                            angularaxis = dict(
                                direction='clockwise',
                                rotation=90,
                                gridcolor='rgb(169,169,169)',
                                griddash='dash',
                                gridwidth = 0.5,
                                linecolor='rgb(169,169,169)',
                                linewidth = 0.5,
                                showgrid = True,
                                showline = True,
                                showticklabels = True,
                                tickmode = 'array',
                                ticktext = ['N','','','','','','',''],
                                tickvals = [0, 45, 90, 135, 180, 225, 270, 315],
                                tickfont = dict(
                                    size = 12,
                                    ),
                                ),
                            bgcolor='white',
                            radialaxis = dict(
                                title=dict(
                                    text = 'Average Period [s]',
                                    font = dict(
                                        size= 10,
                                        ),
                                    ),
                                autorange=False,
                                angle=22.5,
                                gridcolor='rgb(169,169,169)',
                                griddash='dash',
                                gridwidth = 0.5,
                                linewidth = 1,
                                nticks = 8,
                                range =rng['period_avg'],
                                showgrid = True,
                                showline = False,
                                tickangle = 22.5,
                                tickfont = dict(
                                    size = 10,
                                    ),
                                ),
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            ),
                        # plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=10,t=70,pad=4),
                        )
                    ),
                wave_swh = go.Figure(
                    go.Scatter(
                        x = df_wave['dt_str'],
                        y = df_wave['swh'],
                        customdata=np.stack(
                            (
                                df_wave['dive'],
                                df_wave['dt_str'],
                                np.where(df_wave['mwd'].isna(), '-', df_wave['mwd'].map('{:.0f}'.format)),
                                df_wave['period_peak'],
                                df_wave['period_avg'],
                                df_wave['period_zero'],
                                ), 
                            -1
                            ),
                        hovertemplate='<br>'.join([
                            'Dive <b>%{customdata[0]:.0f}</b>',
                            '%{customdata[1]|%Y-%m-%d %H:%M}Z',
                            'H<sub>m0</sub> = %{y:.2f} m',
                            'θ<sub>mean</sub> = %{customdata[2]}°',
                            'T<sub>peak</sub> = %{customdata[3]:.0f} s',
                            'T<sub>avg</sub> = %{customdata[4]:.1f} s',
                            'T<sub>0</sub> = %{customdata[5]:.1f} s',
                            '<extra></extra>',
                            ]),
                        line=dict(
                            color='black',
                            width=2,
                            ),
                        marker=dict(
                            color=[ colors[x] for x in df_wave['dive'].values ],
                            line=dict(
                                color='rgb(0,0,0)',
                                width=0.5,
                                ),
                            symbol='cross',
                            size=6,
                            ),
                        mode='lines+markers',
                        showlegend=False,
                        ),
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Significant Wave Height'.format(float_id)),
                        xaxis=dict(
                            title='',
                            autorange=False,
                            range=rng['time'],
                            type='date',
                            ),
                        yaxis=dict(
                            title='Significant Wave Height, H<sub>m0</sub> [m]',
                            autorange=False,
                            range=rng['swh'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        legend=dict(
                            # title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                wave_period = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Average Wave Period'.format(float_id)),
                        xaxis=dict(
                            title='',
                            autorange=False,
                            range=rng['time'],
                            type='date',
                            ),
                        yaxis=dict(
                            title='Period [s]',
                            autorange=False,
                            range=rng['period'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        hovermode='x',
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                wave_spectra_accel_Cxy_linear = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Wave Horizontal Acceleration Co-Spectra (C<sub>XY</sub>)'.format(float_id)),
                        xaxis=dict(
                            title='Frequency [Hz]',
                            autorange=False,
                            range=rng['freq_g']
                            ),
                        yaxis=dict(
                            title='Co-Spectral Density (C<sub>XY</sub>) [g<sup>2</sup> Hz<sup>−1</sup>]',
                            autorange=False,
                            range=rng['Cxy_g'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                wave_spectra_accel_Sxx = go.Figure(
                    layout=dict(
                    showlegend = True,
                    title = dict(text='{}: Wave East-West Horizontal Acceleration Spectra (S<sub>XX</sub>)'.format(float_id)),
                    xaxis=dict(
                        title='Frequency [Hz]',
                        autorange=False,
                        range=rng['freq_g']
                        ),
                    yaxis=dict(
                        title='Power Spectral Density (S<sub>XX</sub>) [g<sup>2</sup> Hz<sup>−1</sup>]',
                        autorange=False,
                        range=np.log10(rng['Sxx_g']),
                        type='log',
                        ),
                    hoverlabel=dict(
                        font=dict(
                            family='Consolas, monospace',
                            size=14,
                            ),
                        ),
                    legend=dict(
                        title='Dive',
                        ),
                    plot_bgcolor='white',
                    margin=dict(l=10,r=10,b=20,t=50,pad=4)
                    ),
                    ),
                wave_spectra_accel_Sxx_linear = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Wave East-West Horizontal Acceleration Spectra (S<sub>XX</sub>)'.format(float_id)),
                        xaxis=dict(
                            title='Frequency [Hz]',
                            autorange=False,
                            range=rng['freq_g']
                            ),
                        yaxis=dict(
                            title='Power Spectral Density (S<sub>XX</sub>) [g<sup>2</sup> Hz<sup>−1</sup>]',
                            autorange=False,
                            range=rng['Sxx_g'],
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                wave_spectra_accel_Syy = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Wave North-South Horizontal Acceleration Spectra (S<sub>YY</sub>)'.format(float_id)),
                        xaxis=dict(
                            title='Frequency [Hz]',
                            autorange=False,
                            range=rng['freq_g']
                            ),
                        yaxis=dict(
                            title='Power Spectral Density (S<sub>YY</sub>) [g<sup>2</sup> Hz<sup>−1</sup>]',
                            autorange=False,
                            range=np.log10(rng['Syy_g']),
                            type='log',
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                wave_spectra_accel_Syy_linear = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Wave North-South Horizontal Acceleration Spectra (S<sub>YY</sub>)'.format(float_id)),
                        xaxis=dict(
                            title='Frequency [Hz]',
                            autorange=False,
                            range=rng['freq_g']
                            ),
                        yaxis=dict(
                            title='Power Spectral Density (S<sub>YY</sub>) [g<sup>2</sup> Hz<sup>−1</sup>]',
                            autorange=False,
                            range=rng['Syy_g'],
                            # type='log',
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),                                
                wave_spectra_accel_Szz = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Wave Vertical Acceleration Spectra (S<sub>ZZ</sub>)'.format(float_id)),
                        xaxis=dict(
                            title='Frequency [Hz]',
                            autorange=False,
                            range=rng['freq_g']
                            ),
                        yaxis=dict(
                            title='Power Spectral Density (S<sub>ZZ</sub>) [g<sup>2</sup> Hz<sup>−1</sup>]',
                            autorange=False,
                            range=np.log10(rng['Szz_g']),
                            type='log',
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                wave_spectra_accel_Szz_linear = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Wave Vertical Acceleration Spectra (S<sub>ZZ</sub>)'.format(float_id)),
                        xaxis=dict(
                            title='Frequency [Hz]',
                            autorange=False,
                            range=rng['freq_g']
                            ),
                        yaxis=dict(
                            title='Power Spectral Density (S<sub>ZZ</sub>) [g<sup>2</sup> Hz<sup>−1</sup>]',
                            autorange=False,
                            range=rng['Szz_g'],
                            # type='log',
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                wave_spectra_disp_Cxy_linear = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Wave Horizontal Heave Co-Spectra (C<sub>XY</sub>)'.format(float_id)),
                        xaxis=dict(
                            title='Frequency [Hz]',
                            autorange=False,
                            range=rng['freq']
                            ),
                        yaxis=dict(
                            title='Co-Spectral Density (X<sub>XY</sub>) [m<sup>2</sup> Hz<sup>−1</sup>]',
                            autorange=False,
                            range=rng['Cxy'],
                            # type='log',
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                wave_spectra_disp_Sxx = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Wave East-West Horizontal Heave Spectra (S<sub>XX</sub>)'.format(float_id)),
                        xaxis=dict(
                            title='Frequency [Hz]',
                            autorange=False,
                            range=rng['freq']
                            ),
                        yaxis=dict(
                            title='Power Spectral Density (S<sub>XX</sub>) [m<sup>2</sup> Hz<sup>−1</sup>]',
                            autorange=False,
                            range=np.log10(rng['Sxx']),
                            type='log',
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                wave_spectra_disp_Sxx_linear = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Wave East-West Horizontal Heave Spectra (S<sub>XX</sub>)'.format(float_id)),
                        xaxis=dict(
                            title='Frequency [Hz]',
                            autorange=False,
                            range=rng['freq']
                            ),
                        yaxis=dict(
                            title='Power Spectral Density (S<sub>XX</sub>) [m<sup>2</sup> Hz<sup>−1</sup>]',
                            autorange=False,
                            range=rng['Sxx'],
                            # type='log',
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                wave_spectra_disp_Syy = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Wave North-South Horizontal Heave Spectra (S<sub>YY</sub>)'.format(float_id)),
                        xaxis=dict(
                            title='Frequency [Hz]',
                            autorange=False,
                            range=rng['freq']
                            ),
                        yaxis=dict(
                            title='Power Spectral Density (S<sub>YY</sub>) [m<sup>2</sup> Hz<sup>−1</sup>]',
                            autorange=False,
                            range=np.log10(rng['Syy']),
                            type='log',
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                wave_spectra_disp_Syy_linear = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Wave North-South Horizontal Heave Spectra (S<sub>YY</sub>)'.format(float_id)),
                        xaxis=dict(
                            title='Frequency [Hz]',
                            autorange=False,
                            range=rng['freq']
                            ),
                        yaxis=dict(
                            title='Power Spectral Density (S<sub>YY</sub>) [m<sup>2</sup> Hz<sup>−1</sup>]',
                            autorange=False,
                            range=rng['Syy'],
                            # type='log',
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),                                
                wave_spectra_disp_Szz = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Wave Vertical Heave Spectra (S<sub>ZZ</sub>)'.format(float_id)),
                        xaxis=dict(
                            title='Frequency [Hz]',
                            autorange=False,
                            range=rng['freq']
                            ),
                        yaxis=dict(
                            title='Power Spectral Density (S<sub>ZZ</sub>) [m<sup>2</sup> Hz<sup>−1</sup>]',
                            autorange=False,
                            range=np.log10(rng['Szz']),
                            type='log',
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                wave_spectra_disp_Szz_linear = go.Figure(
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Wave Vertical Heave Spectra (S<sub>ZZ</sub>)'.format(float_id)),
                        xaxis=dict(
                            title='Frequency [Hz]',
                            autorange=False,
                            range=rng['freq']
                            ),
                        yaxis=dict(
                            title='Power Spectral Density (S<sub>ZZ</sub>) [m<sup>2</sup> Hz<sup>−1</sup>]',
                            autorange=False,
                            range=rng['Szz'],
                            # type='log',
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                wave_waterfall_accel_Szz = go.Figure(
                    data = go.Heatmap(
                        x=wg['x'],
                        y=wg['y'],
                        z=np.round(np.where(wg['Szz_g'] > .001, np.log10(np.where(wg['Szz_g'] > .001, wg['Szz_g'], 1)), np.where(np.isnan(wg['Szz_g']), np.nan, -3)), 3).astype(np.float32),
                        zauto=False,
                        zmin=-2.7,
                        zmax=-0.7,
                        connectgaps=True,
                        colorbar=dict(
                            title=dict(
                                text='Power Spectral Density (S<sub>ZZ</sub>) [g<sup>2</sup> Hz<sup>−1</sup>]',
                                side='top'
                                ), 
                            tickvals=[ -2.5, -2, -1.5, -1, -0.5],
                            ticktext=[ '10<sup>−2.5</sup>', '10<sup>−2.0</sup>','10<sup>−1.5</sup>', '10<sup>−1.0</sup>', '10<sup>−0.5</sup>'],
                            thickness=20,
                            orientation='h',
                            ),
                        colorscale=[
                            [0.00, "rgb(255,255,255)"], 
                            [0.40, "rgb(227,235,245)"], 
                            [0.55, "rgb(156,185,216)"], 
                            [0.70, "rgb(138,86,167)"], 
                            [0.85, "rgb(78,0,76)"], 
                            [1.00, "rgb(245,7,7)"], 
                            ],
                        customdata=wg['cd'],
                        hovertemplate='<br>'.join([
                            'Dive <b>%{customdata[0]}</b>',
                            '%{x|%Y-%m-%d %H:%M}Z',
                            'f = %{y:.3f} Hz',
                            'Szz = %{customdata[2]} g<sup>2</sup> Hz<sup>−1</sup> (%{customdata[1]} m<sup>2</sup> Hz<sup>−1</sup>)',
                            'θ<sub>1</sub> = %{customdata[3]}°',
                            '<extra></extra>',
                            ]),
                        zsmooth='best',
                        ),
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Wave Vertical Acceleration Spectra'.format(float_id)),
                        xaxis=dict(
                            title='',
                            autorange=False,
                            range=rng['time']
                            ),
                        yaxis=dict(
                            title='Frequency [Hz]',
                            autorange=False,
                            range=rng['freq_g']
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                wave_waterfall_accel_Szz_linear = go.Figure(
                    data = go.Heatmap(
                        x=wg['x'],
                        y=wg['y'],
                        z=wg['Szz_g'].astype(np.float32),
                        zauto=False,
                        zmin=0,
                        zmax=0.20,
                        connectgaps=True,
                        colorbar=dict(
                            title=dict(
                                text='Power Spectral Density (S<sub>ZZ</sub>) [g<sup>2</sup> Hz<sup>−1</sup>]',
                                side='top'
                                ), 
                            tickvals=[0, 0.05, 0.10, 0.15, 0.20],
                            ticktext=['0', '0.05', '0.10', '0.15', '0.20'],
                            # side='top',
                            thickness=20,
                            orientation='h',
                            ),
                        # colorscale='BuPu',
                        colorscale=[
                            [0.0, "rgb(255,255,255)"], 
                            [0.01, "rgb(255,255,255)"], 
                            [0.10, "rgb(156,185,216)"], 
                            [0.33, "rgb(138,86,167)"], 
                            [0.90, "rgb(78,0,76)"], 
                            [1.00, "rgb(245,7,7)"], 
                            ],
                        customdata=wg['cd'],
                        hovertemplate='<br>'.join([
                            'Dive <b>%{customdata[0]}</b>',
                            '%{x|%Y-%m-%d %H:%M}Z',
                            'f = %{y:.3f} Hz',
                            'Szz = %{customdata[2]} g<sup>2</sup> Hz<sup>−1</sup> (%{customdata[1]} m<sup>2</sup> Hz<sup>−1</sup>)',
                            'θ<sub>1</sub> = %{customdata[3]}°',
                            '<extra></extra>',
                            ]),
                        zsmooth='best',
                    ),
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Wave Vertical Acceleration Spectra'.format(float_id)),
                        xaxis=dict(
                            title='',
                            autorange=False,
                            range=rng['time']
                            ),
                        yaxis=dict(
                            title='Frequency [Hz]',
                            autorange=False,
                            range=rng['freq_g']
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                wave_waterfall_disp_Szz = go.Figure(
                    data = go.Heatmap(
                        x=wg['x'],
                        y=wg['y'],
                        z=np.round(np.where(wg['Szz'] > .01, np.log10(np.where(wg['Szz'] > .01, wg['Szz'], 1)), np.where(np.isnan(wg['Szz']), np.nan, -2)), 3).astype(np.float32),
                        zauto=False,
                        zmin=-2,
                        zmax=2.2,
                        connectgaps=True,
                        colorbar=dict(
                            title=dict(
                                text='Power Spectral Density (S<sub>ZZ</sub>) [m<sup>2</sup> Hz<sup>−1</sup>]', 
                                side='top'
                                ), 
                            nticks=5,
                            tickvals=[-2, -1, 0, 1, 2],
                            ticktext=['10<sup>−2</sup>', '10<sup>−1</sup>', '10<sup>0</sup>', '10<sup>1</sup>', '10<sup>2</sup>'],
                            thickness=20,
                            orientation='h',
                            ),
                        colorscale=[
                            [0.00, "rgb(255,255,255)"], 
                            [0.40, "rgb(227,235,245)"], 
                            [0.55, "rgb(156,185,216)"], 
                            [0.70, "rgb(138,86,167)"], 
                            [0.85, "rgb(78,0,76)"], 
                            [1.00, "rgb(245,7,7)"], 
                            ],
                        customdata=wg['cd'],
                        hovertemplate='<br>'.join([
                            'Dive <b>%{customdata[0]}</b>',
                            '%{x|%Y-%m-%d %H:%M}Z',
                            'f = %{y:.3f} Hz',
                            'Szz = %{customdata[1]} m<sup>2</sup> Hz<sup>−1</sup> (%{customdata[2]} g<sup>2</sup> Hz<sup>−1</sup>)',
                            'θ<sub>1</sub> = %{customdata[3]}°',
                            '<extra></extra>',
                            ]),
                        zsmooth='best',
                        ),
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Wave Vertical Heave Spectra'.format(float_id)),
                        xaxis=dict(
                            title='',
                            autorange=False,
                            range=rng['time']
                            ),
                        yaxis=dict(
                            title='Frequency [Hz]',
                            autorange=False,
                            range=rng['freq']
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            # font=dict(size=10)
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                wave_waterfall_disp_Szz_linear = go.Figure(
                    data = go.Heatmap(
                        x=wg['x'],
                        y=wg['y'],
                        z=wg['Szz'].astype(np.float32),
                        zauto=False,
                        zmin=0,
                        zmax=100,
                        connectgaps=True,
                        colorbar=dict(
                            title=dict(
                                text='Power Spectral Density (S<sub>ZZ</sub>) [m<sup>2</sup> Hz<sup>−1</sup>]', 
                                side='top'
                                ), 
                            tickvals=[0, 20, 40, 60, 80, 100],
                            ticktext=['0', '20', '40', '60', '80', '100'],
                            thickness=20,
                            orientation='h',
                            ),
                        colorscale=[
                            [0.0, "rgb(255,255,255)"], 
                            [0.005, "rgb(156,185,216)"], 
                            [0.10, "rgb(138,86,167)"], 
                            [0.90, "rgb(78,0,76)"], 
                            [1.00, "rgb(245,7,7)"], 
                            ],
                        customdata=wg['cd'],
                        hovertemplate='<br>'.join([
                            'Dive <b>%{customdata[0]}</b>',
                            '%{x|%Y-%m-%d %H:%M}Z',
                            'f = %{y:.3f} Hz',
                            'Szz = %{customdata[1]} m<sup>2</sup> Hz<sup>−1</sup> (%{customdata[2]} g<sup>2</sup> Hz<sup>−1</sup>)',
                            'θ<sub>1</sub> = %{customdata[3]}°',
                            '<extra></extra>',
                            ]),
                        zsmooth='best',
                    ),
                    layout=dict(
                        showlegend = True,
                        title = dict(text='{}: Wave Vertical Heave Spectra'.format(float_id)),
                        xaxis=dict(
                            title='',
                            autorange=False,
                            range=rng['time']
                            ),
                        yaxis=dict(
                            title='Frequency [Hz]',
                            autorange=False,
                            range=rng['freq']
                            ),
                        hoverlabel=dict(
                            font=dict(
                                family='Consolas, monospace',
                                size=14,
                                ),
                            ),
                        legend=dict(
                            title='Dive',
                            ),
                        plot_bgcolor='white',
                        margin=dict(l=10,r=10,b=20,t=50,pad=4)
                        )
                    ),
                )
                

            # Add traces - wave period
            
            figs['wave_period'].add_trace(
                go.Scatter(
                    x = df_wave['dt_str'],
                    y = df_wave['period_zero'],
                    hoverinfo='none',
                    line=dict(
                        color='rgb(194,204,204)',
                        width=2,
                        dash='dot',
                        ),
                    mode='lines',
                    name='Zero-crossing',
                    ),
                )
            
            figs['wave_period'].add_trace(
                go.Scatter(
                    x = df_wave['dt_str'],
                    y = np.round(df_wave['period_peak'], 0),
                    hoverinfo='none',
                    line=dict(
                        color='rgb(194,204,204)',
                        width=1,
                        ),
                    mode='lines',
                    name='Dominant'
                    ),
                )
            
            figs['wave_period'].add_trace(
                go.Scatter(
                    x = df_wave['dt_str'],
                    y = df_wave['period_avg'],
                    customdata=np.stack(
                        (
                            df_wave['dive'],
                            df_wave['dt_str'],
                            df_wave['swh'],
                            np.where(df_wave['mwd'].isna(), '-', df_wave['mwd'].map('{:.0f}'.format)),
                            df_wave['period_peak'],
                            df_wave['period_zero'],
                            ), 
                        -1
                        ),
                    hovertemplate='<br>'.join([
                        'Dive <b>%{customdata[0]:.0f}</b>',
                        '%{customdata[1]|%Y-%m-%d %H:%M}Z',
                        'H<sub>m0</sub> = %{customdata[2]:.2f} m',
                        'θ<sub>mean</sub> = %{customdata[3]}°',
                        'T<sub>peak</sub> = %{customdata[4]:.0f} s',
                        'T<sub>avg</sub> = %{y:.1f} s',
                        'T<sub>0</sub> = %{customdata[5]:.1f} s',
                        '<extra></extra>',
                        ]),
                    
                    line=dict(
                        color='black',
                        width=2,
                        ),
                    marker=dict(
                        color=[ colors[x] for x in df_wave['dive'].values ],
                        line=dict(
                            color='rgb(0,0,0)',
                            width=0.5,
                            ),
                        symbol='cross',
                        size=6,
                        ),
                    # mode='lines+markers',
                    mode='lines+markers',
                    name='Average'
                    ),
                )
            
            # Add traces - mean wave direction
            
            i=0
            for dive in dives:
            
                try:
                
                    df_wave_dive = df_wave[df_wave['dive'] == dive]
                    
                    if len(df_wave_dive) < 1:
                        i = i+1
                        continue
                    
                    dt_str = df_wave_dive['dt_str'].values[0]
                    dt_str = dt_str[0:10] + ' ' + dt_str[11:16] + 'Z'
            
                    figs['wave_mwm'].add_trace(go.Scatterpolar(
                        r = df_wave_dive['period_avg'],
                        theta = df_wave_dive['mwd'],
                        customdata=np.stack((
                                df_wave_dive['swh'],
                                np.where(df_wave_dive['mwd'].isna(), '-', df_wave_dive['mwd'].map('{:.0f}'.format)),
                                df_wave_dive['period_peak'],
                                df_wave_dive['period_avg'],
                                df_wave_dive['period_zero'],
                                ), 
                            -1
                            ),
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>'.format(dive),
                            dt_str,
                            'H<sub>m0</sub> = %{customdata[0]:.2f} m',
                            'θ<sub>mean</sub> = %{customdata[1]}°',
                            'T<sub>peak</sub> = %{customdata[2]:.0f} s',
                            'T<sub>avg</sub> = %{customdata[3]:.1f} s',
                            'T<sub>0</sub> = %{customdata[4]:.1f} s',
                            '<extra></extra>',
                            ]),
                        marker=dict(
                            color = colors[dive],
                            size = df_wave_dive['swh'].values[0] * 60 / 10 + 4,
                            line = dict(
                                color='rgb(0,0,0)' ,
                                width=0.3
                                ),
                            ),
                        mode='markers',
                        name = '{}'.format(dive),
                        # opacity=0.7,
                        ))
                
                except Exception as exc:
                    errstr = 'Failed to add traces to mean wave direction plot for float {}, dive {}'.format(float_id, dive)
                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                    
                i = i+1
                
            figs['wave_mwm'].add_trace(go.Scatterpolar( 
                r = [rng['period_avg'][1]*0.90,rng['period_avg'][1]*0.93,rng['period_avg'][1]*0.95,rng['period_avg'][1]*0.955],
                theta = [-73, -66, -62.5, -60.6],
                hoverinfo = 'none',
                marker=dict(
                    color = 'rgb(255,255,255)',
                    size = [ x * 60 / 10 + 4 for x in [10,5,2,1]] ,
                    line = dict(
                        color='rgb(0,0,0)' ,
                        width=1
                        ),
                    ),
                text=['10m', '5m', '2', '1'],
                textfont=dict(
                    size=[14, 12, 10, 8],
                    ),
                textposition=['middle center','middle center','middle center','middle center'],    
                mode='markers+text',
                name = 'SWH',
                opacity=0.8,
                ))   
            
            
            # Add constant acceleration spectral density lines to vertical displacement spectra plot   
            
            for x in np.arange(-3.5, 0.5, 0.5): 
                f = np.arange(0.02, 1.255, 0.005)
                y = (5 * (10 ** x)) * 9.80665**2 / ((2*math.pi*f)**4)
                f = np.extract((y > 0.001) & (y < 500), f)
                y = np.extract((y > 0.001) & (y < 500), y)
                # y = np.where((y < 0.001) | (y > 2*rng['Szz'][1]), np.nan, y)
                figs['wave_spectra_disp_Szz'].add_trace(
                    go.Scatter(
                        x = f,
                        y = y,
                        hoverinfo='none',  
                        line=dict(
                            width = 1.0,
                            color = 'rgb(222,222,222)',
                            ),
                        mode = 'lines',
                        showlegend = False,
                        )
                    )
                
            # Add shaded region and text to vertical displacement spectra plot    
                
            f = np.arange(0.02, 1.255, 0.005)
            y = (0.0005) * 9.80665**2 / ((2*math.pi*f)**4)
            # f = np.extract((y > 0.001) & (y < 2*rng['Szz'][1]), f)
            # y = np.extract((y > 0.001) & (y < 2*rng['Szz'][1]), y)
            # y = np.where((y < 0.001) | (y > 2*rng['Szz'][1]), np.nan, y)
            f = np.extract(y < 500, f)
            y = np.extract(y < 500, y)
            y = np.where((y < 0.001) , 0.001, y)
            figs['wave_spectra_disp_Szz'].add_trace(
                go.Scatter(
                    x = f,
                    y = y,
                    fill = 'tozeroy',
                    fillcolor='rgba(244,244,244,0.7)',
                    hoverinfo='none',  
                    line=dict(
                        width = 1.0,
                        color = 'rgb(222,222,222)',
                        ),
                    mode = 'lines',
                    # name = '<5E-4 g<sup>2</sup>Hz<sup>−1</sup>',
                    showlegend = False,
                    )
                )
                
                
            # Add labels to constant acceleration spectral density lines
                
            f = np.array([ 0.50 ])
            x = np.array([ 5 ])
            y = x * 9.80665**2 / ((2*math.pi*f)**4)
            figs['wave_spectra_disp_Szz'].add_trace(
                go.Scatter(
                    x = f,
                    y = y,
                    mode = 'text',
                    hoverinfo='skip',
                    text=[ '5g<sup>2</sup>Hz<sup>−1</sup>' ],
                    textposition=[ 'middle center' ],   
                    textfont=dict(
                        size=12,
                        ),
                    # name = '<5E-4 g<sup>2</sup>Hz<sup>−1</sup>',
                    showlegend = False,
                    )
                )
            x = np.array([ 0.5 ])
            y = x * 9.80665**2 / ((2*math.pi*f)**4)
            figs['wave_spectra_disp_Szz'].add_trace(
                go.Scatter(
                    x = f,
                    y = y,
                    mode = 'text',
                    hoverinfo='skip',
                    text=[ '0.5' ],
                    textposition=[ 'middle center' ],   
                    textfont=dict(
                        size=12,
                        ),
                    # name = '<5E-4 g<sup>2</sup>Hz<sup>−1</sup>',
                    showlegend = False,
                    )
                )
            x = np.array([ 0.05 ])
            y = x * 9.80665**2 / ((2*math.pi*f)**4)
            figs['wave_spectra_disp_Szz'].add_trace(
                go.Scatter(
                    x = f,
                    y = y,
                    mode = 'text',
                    hoverinfo='skip',
                    text=[ '0.05' ],
                    textposition=[ 'middle center' ],   
                    textfont=dict(
                        size=12,
                        ),
                    # name = '<5E-4 g<sup>2</sup>Hz<sup>−1</sup>',
                    showlegend = False,
                    )
                )
            
            del f, y, x
            
            # Add traces - wave spectra    
                
            i=0
            for dive in dives:
            
                try:
                
                    df_wave_spectra_dive = df_wave_spectra[df_wave_spectra['dive'] == dive]
                    df_wave_dive = df_wave[df_wave['dive'] == dive]
                    
                    if len(df_wave_spectra_dive) < 1:
                        i = i+1
                        continue
                    
                    if len(df_wave_dive) < 1:
                        i = i+1
                        continue
                    
                    dt_str = df_wave_dive['dt_str'].values[0]
                    dt_str = dt_str[0:10] + ' ' + dt_str[11:16] + 'Z'

                    figs['wave_spectra_accel_Cxy_linear'].add_trace(
                        go.Scatter(
                            x = df_wave_spectra_dive['freq'],
                            y = df_wave_spectra_dive['Cxy_g'],
                            customdata=np.stack(
                                (
                                    df_wave_spectra_dive['Cxy'],
                                    # np.where(df_wave_spectra_dive['theta1'].isna(), '-', df_wave_spectra_dive['theta1'].map('{:.0f}'.format)),
                                    ), 
                                -1
                                ),
                            hovertemplate='<br>'.join([
                                'Dive <b>{}</b>'.format(dive),
                                dt_str,
                                'f = %{x:.3f} Hz',
                                'C<sub>XY</sub> = %{y:.3f} g<sup>2</sup> Hz<sup>−1</sup> (%{customdata[0]:.2f} m<sup>2</sup> Hz<sup>−1</sup>)',
                                '<extra></extra>',
                                # 'θ<sub>1</sub> = %{customdata[1]}°',
                                ]),
                            line=dict(
                                color=colors[dive],
                                width=2 if dive == dives[-1] else 1.2,
                                ),
                            mode='lines',
                            name='{}'.format(dive)
                            ),
                        )

                    figs['wave_spectra_accel_Sxx'].add_trace(
                        go.Scatter(
                            x = df_wave_spectra_dive['freq'],
                            y = df_wave_spectra_dive['Sxx_g'],
                            customdata=np.stack(
                                (
                                    df_wave_spectra_dive['Sxx'],
                                    # df_wave_spectra_dive['Syy'],
                                    # df_wave_spectra_dive['Syy_g'],
                                    # df_wave_spectra_dive['Szz'],
                                    # df_wave_spectra_dive['Szz_g'],
                                    # np.where(df_wave_spectra_dive['theta1'].isna(), '-', df_wave_spectra_dive['theta1'].map('{:.0f}'.format)),
                                    ), 
                                -1
                                ),
                            hovertemplate='<br>'.join([
                                'Dive <b>{}</b>'.format(dive),
                                dt_str,
                                'f = %{x:.3f} Hz',
                                'S<sub>XX</sub> = %{y:.3f} g<sup>2</sup> Hz<sup>−1</sup> (%{customdata[0]:.2f} m<sup>2</sup> Hz<sup>−1</sup>)',
                                '<extra></extra>',
                                # 'θ<sub>1</sub> = %{customdata[1]}°',
                                # 'S<sub>YY</sub> = %{customdata[1]:.3f} g<sup>2</sup> Hz<sup>−1</sup> (%{customdata[2]:.2f} m<sup>2</sup> Hz<sup>−1</sup>)',
                                # 'S<sub>ZZ</sub> = %{customdata[3]:.3f} g<sup>2</sup> Hz<sup>−1</sup> (%{customdata[4]:.2f} m<sup>2</sup> Hz<sup>−1</sup>)',
                                ]),
                            line=dict(
                                color=colors[dive],
                                width=2 if dive == dives[-1] else 1.2,
                                ),
                            mode='lines',
                            name='{}'.format(dive)
                            ),
                        )
                    figs['wave_spectra_accel_Sxx_linear'].add_trace(
                        go.Scatter(
                            x = df_wave_spectra_dive['freq'],
                            y = df_wave_spectra_dive['Sxx_g'],
                            customdata=np.stack(
                                (
                                    df_wave_spectra_dive['Sxx'],
                                    # np.where(df_wave_spectra_dive['theta1'].isna(), '-', df_wave_spectra_dive['theta1'].map('{:.0f}'.format)),
                                    ), 
                                -1
                                ),
                            hovertemplate='<br>'.join([
                                'Dive <b>{}</b>'.format(dive),
                                dt_str,
                                'f = %{x:.3f} Hz',
                                'S<sub>XX</sub> = %{y:.3f} g<sup>2</sup> Hz<sup>−1</sup> (%{customdata[0]:.2f} m<sup>2</sup> Hz<sup>−1</sup>)',
                                '<extra></extra>',
                                # 'θ<sub>1</sub> = %{customdata[1]}°',
                                ]),
                            line=dict(
                                color=colors[dive],
                                width=2 if dive == dives[-1] else 1.2,
                                ),
                            mode='lines',
                            name='{}'.format(dive)
                            ),
                        )
                        
                    figs['wave_spectra_accel_Syy'].add_trace(
                        go.Scatter(
                            x = df_wave_spectra_dive['freq'],
                            y = df_wave_spectra_dive['Syy_g'],
                            customdata=np.stack(
                                (
                                    df_wave_spectra_dive['Syy'],
                                    # np.where(df_wave_spectra_dive['theta1'].isna(), '-', df_wave_spectra_dive['theta1'].map('{:.0f}'.format)),
                                    ), 
                                -1
                                ),
                            hovertemplate='<br>'.join([
                                'Dive <b>{}</b>'.format(dive),
                                dt_str,
                                'f = %{x:.3f} Hz',
                                'S<sub>YY</sub> = %{y:.3f} g<sup>2</sup> Hz<sup>−1</sup> (%{customdata[0]:.2f} m<sup>2</sup> Hz<sup>−1</sup>)',
                                '<extra></extra>',
                                # 'θ<sub>1</sub> = %{customdata[1]}°',
                                ]),
                            line=dict(
                                color=colors[dive],
                                width=2 if dive == dives[-1] else 1.2,
                                ),
                            mode='lines',
                            name='{}'.format(dive)
                            ),
                        )
                    figs['wave_spectra_accel_Syy_linear'].add_trace(
                        go.Scatter(
                            x = df_wave_spectra_dive['freq'],
                            y = df_wave_spectra_dive['Syy_g'],
                            customdata=np.stack(
                                (
                                    df_wave_spectra_dive['Syy'],
                                    # np.where(df_wave_spectra_dive['theta1'].isna(), '-', df_wave_spectra_dive['theta1'].map('{:.0f}'.format)),
                                    ), 
                                -1
                                ),
                            hovertemplate='<br>'.join([
                                'Dive <b>{}</b>'.format(dive),
                                dt_str,
                                'f = %{x:.3f} Hz',
                                'S<sub>YY</sub> = %{y:.3f} g<sup>2</sup> Hz<sup>−1</sup> (%{customdata[0]:.2f} m<sup>2</sup> Hz<sup>−1</sup>)',
                                '<extra></extra>',
                                # 'θ<sub>1</sub> = %{customdata[1]}°',
                                ]),
                            line=dict(
                                color=colors[dive],
                                width=2 if dive == dives[-1] else 1.2,
                                ),
                            mode='lines',
                            name='{}'.format(dive)
                            ),
                        )

                    figs['wave_spectra_accel_Szz'].add_trace(
                        go.Scatter(
                            x = df_wave_spectra_dive['freq'],
                            y = df_wave_spectra_dive['Szz_g'],
                            customdata=np.stack(
                                (
                                    df_wave_spectra_dive['Szz'],
                                    # np.where(df_wave_spectra_dive['theta1'].isna(), '-', df_wave_spectra_dive['theta1'].map('{:.0f}'.format)),
                                    ), 
                                -1
                                ),
                            hovertemplate='<br>'.join([
                                'Dive <b>{}</b>'.format(dive),
                                dt_str,
                                'f = %{x:.3f} Hz',
                                'S<sub>ZZ</sub> = %{y:.3f} g<sup>2</sup> Hz<sup>−1</sup> (%{customdata[0]:.2f} m<sup>2</sup> Hz<sup>−1</sup>)',
                                '<extra></extra>',
                                # 'θ<sub>1</sub> = %{customdata[1]}°',
                                ]),
                            line=dict(
                                color=colors[dive],
                                width=2 if dive == dives[-1] else 1.2,
                                ),
                            mode='lines',
                            name='{}'.format(dive)
                            ),
                        )
                    figs['wave_spectra_accel_Szz_linear'].add_trace(
                        go.Scatter(
                            x = df_wave_spectra_dive['freq'],
                            y = df_wave_spectra_dive['Szz_g'],
                            customdata=np.stack(
                                (
                                    df_wave_spectra_dive['Szz'],
                                    # np.where(df_wave_spectra_dive['theta1'].isna(), '-', df_wave_spectra_dive['theta1'].map('{:.0f}'.format)),
                                    ), 
                                -1
                                ),
                            hovertemplate='<br>'.join([
                                'Dive <b>{}</b>'.format(dive),
                                dt_str,
                                'f = %{x:.3f} Hz',
                                'S<sub>ZZ</sub> = %{y:.3f} g<sup>2</sup> Hz<sup>−1</sup> (%{customdata[0]:.2f} m<sup>2</sup> Hz<sup>−1</sup>)',
                                '<extra></extra>',
                                # 'θ<sub>1</sub> = %{customdata[1]}°',
                                ]),
                            line=dict(
                                color=colors[dive],
                                width=2 if dive == dives[-1] else 1.2,
                                ),
                            mode='lines',
                            name='{}'.format(dive)
                            ),
                        )

                    figs['wave_spectra_disp_Cxy_linear'].add_trace(
                        go.Scatter(
                            x = df_wave_spectra_dive['freq'],
                            y = df_wave_spectra_dive['Cxy'],
                            customdata=np.stack((
                                    # np.where(df_wave_spectra_dive['theta1'].isna(), '-', df_wave_spectra_dive['theta1'].map('{:.0f}'.format)),
                                    df_wave_spectra_dive['Cxy_g'],
                                    ), 
                                -1
                                ),
                            hovertemplate='<br>'.join([
                                'Dive <b>{}</b>'.format(dive),
                                dt_str,
                                'f = %{x:.3f} Hz',
                                'C<sub>XY</sub> = %{y:.2f} m<sup>2</sup> Hz<sup>−1</sup> (%{customdata[0]:.3f} g<sup>2</sup> Hz<sup>−1</sup>)',
                                '<extra></extra>',
                                # 'θ<sub>1</sub> = %{customdata[0]}°',
                                ]),
                            line=dict(
                                color=colors[dive],
                                width=2 if dive == dives[-1] else 1.2,
                                ),
                            mode='lines',
                            name='{}'.format(dive)
                            ),
                        )

                    figs['wave_spectra_disp_Sxx'].add_trace(
                        go.Scatter(
                            x = df_wave_spectra_dive['freq'],
                            y = df_wave_spectra_dive['Sxx'],
                            customdata=np.stack((
                                    # np.where(df_wave_spectra_dive['theta1'].isna(), '-', df_wave_spectra_dive['theta1'].map('{:.0f}'.format)),
                                    df_wave_spectra_dive['Sxx_g'],
                                    ), 
                                -1
                                ),
                            hovertemplate='<br>'.join([
                                'Dive <b>{}</b>'.format(dive),
                                dt_str,
                                'f = %{x:.3f} Hz',
                                'S<sub>XX</sub> = %{y:.2f} m<sup>2</sup> Hz<sup>−1</sup> (%{customdata[0]:.3f} g<sup>2</sup> Hz<sup>−1</sup>)',
                                '<extra></extra>',
                                # 'θ<sub>1</sub> = %{customdata[0]}°',
                                ]),
                            line=dict(
                                color=colors[dive],
                                width=2 if dive == dives[-1] else 1.2,
                                ),
                            mode='lines',
                            name='{}'.format(dive)
                            ),
                        )
                    figs['wave_spectra_disp_Sxx_linear'].add_trace(
                        go.Scatter(
                            x = df_wave_spectra_dive['freq'],
                            y = df_wave_spectra_dive['Sxx'],
                            customdata=np.stack((
                                    # np.where(df_wave_spectra_dive['theta1'].isna(), '-', df_wave_spectra_dive['theta1'].map('{:.0f}'.format)),
                                    df_wave_spectra_dive['Sxx_g'],
                                    ), 
                                -1
                                ),
                            hovertemplate='<br>'.join([
                                'Dive <b>{}</b>'.format(dive),
                                dt_str,
                                'f = %{x:.3f} Hz',
                                'S<sub>XX</sub> = %{y:.2f} m<sup>2</sup> Hz<sup>−1</sup> (%{customdata[0]:.3f} g<sup>2</sup> Hz<sup>−1</sup>)',
                                '<extra></extra>',
                                # 'θ<sub>1</sub> = %{customdata[0]}°',
                                ]),
                            line=dict(
                                color=colors[dive],
                                width=2 if dive == dives[-1] else 1.2,
                                ),
                            mode='lines',
                            name='{}'.format(dive)
                            ),
                        )
                                                        
                    figs['wave_spectra_disp_Syy'].add_trace(
                        go.Scatter(
                            x = df_wave_spectra_dive['freq'],
                            y = df_wave_spectra_dive['Syy'],
                            customdata=np.stack((
                                    # np.where(df_wave_spectra_dive['theta1'].isna(), '-', df_wave_spectra_dive['theta1'].map('{:.0f}'.format)),
                                    df_wave_spectra_dive['Syy_g'],
                                    ), 
                                -1
                                ),
                            hovertemplate='<br>'.join([
                                'Dive <b>{}</b>'.format(dive),
                                dt_str,
                                'f = %{x:.3f} Hz',
                                'S<sub>YY</sub> = %{y:.2f} m<sup>2</sup> Hz<sup>−1</sup> (%{customdata[0]:.3f} g<sup>2</sup> Hz<sup>−1</sup>)',
                                '<extra></extra>',
                                # 'θ<sub>1</sub> = %{customdata[0]}°',
                                ]),
                            line=dict(
                                color=colors[dive],
                                width=2 if dive == dives[-1] else 1.2,
                                ),
                            mode='lines',
                            name='{}'.format(dive)
                            ),
                        )
                    figs['wave_spectra_disp_Syy_linear'].add_trace(
                        go.Scatter(
                            x = df_wave_spectra_dive['freq'],
                            y = df_wave_spectra_dive['Syy'],
                            customdata=np.stack((
                                    # np.where(df_wave_spectra_dive['theta1'].isna(), '-', df_wave_spectra_dive['theta1'].map('{:.0f}'.format)),
                                    df_wave_spectra_dive['Syy_g'],
                                    ), 
                                -1
                                ),
                            hovertemplate='<br>'.join([
                                'Dive <b>{}</b>'.format(dive),
                                dt_str,
                                'f = %{x:.3f} Hz',
                                'S<sub>YY</sub> = %{y:.2f} m<sup>2</sup> Hz<sup>−1</sup> (%{customdata[0]:.3f} g<sup>2</sup> Hz<sup>−1</sup>)',
                                '<extra></extra>',
                                # 'θ<sub>1</sub> = %{customdata[0]}°',
                                ]),
                            line=dict(
                                color=colors[dive],
                                width=2 if dive == dives[-1] else 1.2,
                                ),
                            mode='lines',
                            name='{}'.format(dive)
                            ),
                        )                                    
                                                    
                    figs['wave_spectra_disp_Szz'].add_trace(
                        go.Scatter(
                            x = df_wave_spectra_dive['freq'],
                            y = df_wave_spectra_dive['Szz'],
                            customdata=np.stack((
                                    round((1/df_wave_spectra_dive['freq']).astype(np.double), 1),
                                    np.where(df_wave_spectra_dive['theta1'].isna(), '-', df_wave_spectra_dive['theta1'].map('{:.0f}'.format)),
                                    round(df_wave_spectra_dive['Szz'] / ( 9.80665**2 / ((2*math.pi*df_wave_spectra_dive['freq'])**4)), 3),
                                    ), 
                                -1
                                ),
                            hovertemplate='<br>'.join([
                                'Dive <b>{}</b>'.format(dive),
                                dt_str,
                                'f = %{x:.3f} Hz',
                                'T = %{customdata[0]:.1f} s',
                                'θ<sub>1</sub> = %{customdata[1]}°',
                                'S<sub>ZZ</sub> = %{y:.2f} m<sup>2</sup> Hz<sup>−1</sup> (%{customdata[2]:.3f} g<sup>2</sup> Hz<sup>−1</sup>)',
                                '<extra></extra>',
                                ]),
                            line=dict(
                                color=colors[dive],
                                width=2 if dive == dives[-1] else 1.2,
                                ),
                            mode='lines',
                            name='{}'.format(dive)
                            ),
                        )
                    figs['wave_spectra_disp_Szz_linear'].add_trace(
                        go.Scatter(
                            x = df_wave_spectra_dive['freq'],
                            y = df_wave_spectra_dive['Szz'],
                            customdata=np.stack((
                                    round((1/df_wave_spectra_dive['freq']).astype(np.double), 1),
                                    np.where(df_wave_spectra_dive['theta1'].isna(), '-', df_wave_spectra_dive['theta1'].map('{:.0f}'.format)),
                                    round(df_wave_spectra_dive['Szz'] / ( 9.80665**2 / ((2*math.pi*df_wave_spectra_dive['freq'])**4)), 3),
                                    ), 
                                -1
                                ),
                            hovertemplate='<br>'.join([
                                'Dive <b>{}</b>'.format(dive),
                                dt_str,
                                'f = %{x:.3f} Hz',
                                'T = %{customdata[0]:.1f} s',
                                'θ<sub>1</sub> = %{customdata[1]}°',
                                'S<sub>ZZ</sub> = %{y:.2f} m<sup>2</sup> Hz<sup>−1</sup> (%{customdata[2]:.3f} g<sup>2</sup> Hz<sup>−1</sup>)',
                                '<extra></extra>',
                                ]),
                            line=dict(
                                color=colors[dive],
                                width=2 if dive == dives[-1] else 1.2,
                                ),
                            mode='lines',
                            name='{}'.format(dive)
                            ),
                        )
                
                except Exception as exc:
                    errstr = 'Failed to add traces to wave spectra plots for float {}, dive {}'.format(float_id, dive)
                    if hasattr(args, 'halt') and args.halt:
                        raise Exception(errstr)
                    logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
                
                i = i+1
                
            # Write plot files
            
            fig_size = dict(
                wave_direction_mean='figWideXL',
                wave_mwm='figWideXXL',
                wave_spectra_accel_Cxy_linear='figWideL',
                wave_spectra_accel_Sxx='figWideL',
                wave_spectra_accel_Sxx_linear='figWideL',
                wave_spectra_accel_Syy='figWideL',
                wave_spectra_accel_Syy_linear='figWideL',
                wave_spectra_accel_Szz='figWideL',
                wave_spectra_accel_Szz_linear='figWideL',
                wave_spectra_disp_Cxy_linear='figWideL',
                wave_spectra_disp_Sxx='figWideL',
                wave_spectra_disp_Sxx_linear='figWideL',
                wave_spectra_disp_Syy='figWideL',
                wave_spectra_disp_Syy_linear='figWideL',
                wave_spectra_disp_Szz='figWideL',
                wave_spectra_disp_Szz_linear='figWideL',
                wave_waterfall_accel_Szz='figWideXL',
                wave_waterfall_accel_Szz_linear='figWideXL',
                wave_waterfall_disp_Szz='figWideXL',
                wave_waterfall_disp_Szz_linear='figWideXL',
                )
            
            if df_wave_spectra['dive'].nunique() < 2:
                DropFigures(figs, [k for k in figs if k.startswith('wave_waterfall_')], 'Fewer than 2 wave dives', float_id)
            if not np.isfinite(pd.to_numeric(df_wave_spectra['theta1'], errors = 'coerce').astype(np.double)).any():
                DropFigures(figs, ['wave_direction_mean'], 'No wave direction data', float_id)
            for fig in list(figs.keys()):
                
                fig_meta = WritePlotImageFiles(
                    id_str = fig, 
                    figure = figs[fig], 
                    float_id = float_id,
                    dpath_float = dpath_float,
                    category = 'wave',
                    size = fig_size[fig] if fig in fig_size.keys() else 'figWide',
                    ts_pos = [1.00, -0.06],
                    showlegend = True,
                    )
                if fig_meta is not None:
                    figs_meta.append(fig_meta)
        
        except Exception as exc:
            errstr = 'Failed to generate wave plots for float {}'.format(float_id)
            if hasattr(args, 'halt') and args.halt:
                raise Exception(errstr)
            logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))

    return figs_meta

def WriteMicrostructurePlots(float_id, float_aggregate_data, dpath_float, dives, max_dive):
    """Write the microstructure plots of a micro-ALTO float; return their figure metadata.

    Takes the shared plot-group parameters; uses float_id, float_aggregate_data and dpath_float.

    Plots the latest dive with 'microstructure' data (the MAPLe board's band-averaged spectra,
    one row per record of each channel, with 'microstructure_bands'):

    - microstructure_profile: the signal variance of each channel against pressure (log scale),
      and one pressure-by-frequency image of log10 of the band-averaged spectrum per channel.
    - microstructure_shear_spectra: the shear channels' band-averaged spectra on log-log axes, one
      line per record, colored by pressure (left out without a shear channel).

    Values are in counts, as the MAPLe board sends them (category 'microstructure'). Returns the
    list of figure metadata dicts from WritePlotImageFiles, empty without microstructure data
    (logged at debug level only). A failure is logged and swallowed unless --halt-on-error (-H)
    is given.
    """

    figs_meta = []

    if 'microstructure' not in float_aggregate_data or len(float_aggregate_data['microstructure']) < 1:
        logger.debug('No microstructure data for float {}'.format(float_id))
        return figs_meta

    try:

        df = float_aggregate_data['microstructure']
        df_bands = float_aggregate_data['microstructure_bands']

        # Latest dive with at least one finite spectrum value
        s_cols = [c for c in df.columns if re.fullmatch(r'S\d+', c)]
        usable = df[np.isfinite(df[s_cols].astype(float)).any(axis=1) & np.isfinite(df['pres'].astype(float))]
        if len(usable) < 1:
            logger.warning('No usable microstructure spectra for float {}'.format(float_id))
            return figs_meta
        dive = int(usable['dive'].max())
        df = df[df['dive'] == dive]
        df_bands = df_bands[df_bands['dive'] == dive]
        channels = df[['ch', 'name']].drop_duplicates().sort_values(['ch', 'name'])['name'].tolist()

        muted, grid = 'rgb(89,99,110)', 'rgb(230,232,235)'
        series = ['rgb(42,111,219)', 'rgb(217,130,43)']     # channel colors, fixed order
        hoverlabel = dict(font=dict(family='Consolas, monospace', size=14))

        def channel(name):
            d = df[df['name'] == name].sort_values('ridx')
            b = df_bands[df_bands['name'] == name].sort_values('band')
            freq = b['freq'].astype(float).values
            spec = d[['S{}'.format(i) for i in range(len(freq))]].astype(float).values
            return d, freq, spec

        t0 = df['dt_epoch'].astype(float).min()
        t1 = df['dt_epoch'].astype(float).max()
        when = ''
        if np.isfinite(t0) and np.isfinite(t1):
            when = ', {} to {} UTC'.format(
                datetime.datetime.fromtimestamp(t0, datetime.timezone.utc).strftime('%Y-%m-%d %H:%M'),
                datetime.datetime.fromtimestamp(t1, datetime.timezone.utc).strftime('%H:%M'))

        figs = dict()

        # Signal variance and spectra images against pressure

        fig = make_subplots(
            rows=1, cols=1 + len(channels), shared_yaxes=True, horizontal_spacing=0.05,
            column_widths=[0.3] + [0.7 / len(channels)] * len(channels))
        for i, name in enumerate(channels):
            d, freq, spec = channel(name)
            pres = d['pres'].astype(float).values
            var = d['sigvar'].astype(float).values
            color = series[i % len(series)]
            fig.add_trace(go.Scatter(
                x=var, y=pres, mode='lines+markers', name=name,
                line=dict(color=color, width=2), marker=dict(size=5, color=color),
                hovertemplate='<br>'.join([
                    'Dive <b>{}</b>: Profile'.format(dive),
                    'channel = ' + name,
                    'p = %{y:.1f} dBar',
                    'variance = %{x:.3g} counts<sup>2</sup>',
                    '<extra></extra>',
                    ])),
                row=1, col=1)
            # Channel label in the panel's lower right corner (the PNG images have no legend)
            fig.add_annotation(x=0.98, y=0.02 + 0.04 * i, xref='x domain', yref='y domain', text=name,
                               showarrow=False, xanchor='right', yanchor='bottom',
                               font=dict(color=color, size=12))
            with np.errstate(divide='ignore', invalid='ignore'):
                z = np.log10(np.where(spec > 0, spec, np.nan))
            fig.add_trace(go.Heatmap(
                x=freq, y=pres, z=np.round(z, 3), colorscale='amp', zmin=1, zmax=8,
                showscale=(i == len(channels) - 1),
                colorbar=dict(title=dict(text='log<sub>10</sub> S [counts<sup>2</sup> Hz<sup>−1</sup>]', side='right'),
                              thickness=15, len=0.9),
                hovertemplate='<br>'.join([
                    'Dive <b>{}</b>: Profile'.format(dive),
                    'channel = ' + name,
                    'p = %{y:.1f} dBar',
                    'f = %{x:.1f} Hz',
                    'log<sub>10</sub> S = %{z:.2f}',
                    '<extra></extra>',
                    ])),
                row=1, col=2 + i)
            fig.update_xaxes(type='log', title_text='{} Spectrum: Frequency [Hz]'.format(name), row=1, col=2 + i)
        # Variance axis over the plausible variances, 10 to 1e11 counts^2 (a failing probe can send
        # 1e-6 or 1e12; shear near the surface reaches about 1e10)
        var_all = df['sigvar'].astype(float).values
        var_all = var_all[np.isfinite(var_all) & (var_all >= 10) & (var_all <= 1e11)]
        var_range = None
        if len(var_all) > 1:
            var_range = [np.log10(var_all.min()) - 0.2, np.log10(var_all.max()) + 0.2]
        fig.update_xaxes(type='log', title_text='Signal Variance [counts<sup>2</sup>]', range=var_range, row=1, col=1)
        fig.update_yaxes(autorange='reversed', title_text='Pressure [dBar]', row=1, col=1)
        fig.update_xaxes(gridcolor=grid, linecolor=muted)
        fig.update_yaxes(gridcolor=grid, linecolor=muted)
        fig.update_layout(
            title=dict(text='{}: Microstructure, Dive {}{}'.format(float_id, dive, when)),
            showlegend=True, legend=dict(title='Channel'), hoverlabel=hoverlabel,
            plot_bgcolor='white', margin=dict(l=10, r=10, b=20, t=50, pad=4))
        figs['microstructure_profile'] = fig

        # Shear spectra on log-log axes, colored by pressure

        shear = [c for c in channels if c.startswith('shear')]
        if shear:
            pmax = max(1.0, np.nanmax(df[df['name'].isin(shear)]['pres'].astype(float).values))
            # Ticks of the pressure color bar at a round step (1, 2, 2.5 or 5 x 10^n), at most 6 intervals
            mag = 10.0 ** np.floor(np.log10(pmax))
            step = next(m * mag for m in (0.1, 0.2, 0.25, 0.5, 1, 2, 2.5, 5, 10) if pmax / (m * mag) <= 6)
            ticks = [round(float(x), 6) for x in np.arange(0, pmax + step / 1000, step)]
            fig = make_subplots(rows=1, cols=len(shear), shared_yaxes=True, horizontal_spacing=0.05)
            for i, name in enumerate(shear):
                d, freq, spec = channel(name)
                for p, s in zip(d['pres'].astype(float).values, spec):
                    if not np.isfinite(p) or not np.isfinite(s).any():
                        continue
                    # DEPTH_BLUES: light at the surface, dark at the deepest record
                    color = plotly.colors.sample_colorscale(DEPTH_BLUES, [float(np.clip(1 - p / pmax, 0, 1))])[0]
                    fig.add_trace(go.Scatter(
                        x=freq, y=s, mode='lines', line=dict(color=color, width=1.5), showlegend=False,
                        hovertemplate='<br>'.join([
                            'Dive <b>{}</b>: Profile'.format(dive),
                            'channel = ' + name,
                            'p = {:.1f} dBar'.format(p),
                            'f = %{x:.2f} Hz',
                            'S = %{y:.3g} counts<sup>2</sup> Hz<sup>−1</sup>',
                            '<extra></extra>',
                            ])),
                        row=1, col=1 + i)
                fig.update_xaxes(type='log', title_text='{} Spectra: Frequency [Hz]'.format(name), row=1, col=1 + i)
            fig.add_trace(go.Scatter(   # color bar of the pressure: -p, so the surface is at the top
                x=[None], y=[None], mode='markers', showlegend=False, hoverinfo='skip',
                marker=dict(size=0, opacity=0, colorscale=DEPTH_BLUES, cmin=-pmax, cmax=0, color=[0],
                            showscale=True,
                            colorbar=dict(title=dict(text='Pressure [dBar]', side='right'), thickness=15, len=0.9,
                                          tickvals=[-x for x in ticks], ticktext=['{:g}'.format(x) for x in ticks]))),
                row=1, col=len(shear))
            fig.update_yaxes(type='log')     # every panel: shared axes don't share the axis type
            fig.update_yaxes(title_text='Spectrum [counts<sup>2</sup> Hz<sup>−1</sup>]', row=1, col=1)
            fig.update_xaxes(gridcolor=grid, linecolor=muted)
            fig.update_yaxes(gridcolor=grid, linecolor=muted)
            fig.update_layout(
                title=dict(text='{}: Shear Spectra, Dive {}{}'.format(float_id, dive, when)),
                showlegend=False, hoverlabel=hoverlabel, plot_bgcolor='white',
                margin=dict(l=10, r=10, b=20, t=50, pad=4))
            figs['microstructure_shear_spectra'] = fig

        for name, fig in figs.items():
            fig_meta = WritePlotImageFiles(
                id_str=name,
                figure=fig,
                float_id=float_id,
                dpath_float=dpath_float,
                category='microstructure',
                size='figWideL',
                ts_pos=[1.00, -0.06],
                showlegend=True,
                )
            if fig_meta is not None:
                figs_meta.append(fig_meta)

    except Exception as exc:
        errstr = 'Failed to generate microstructure plots for float {}'.format(float_id)
        if hasattr(args, 'halt') and args.halt:
            raise Exception(errstr)
        logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))

    return figs_meta

# Colors of the energy plot components, in ENERGY_COMPONENTS order
ENERGY_COLORS = {
    'pump_descent_j': 'rgb(158,202,225)',
    'pump_ascent_j':  'rgb(33,113,181)',
    'air_pump_j':     'rgb(8,48,107)',
    'ctd_profile_j':  'rgb(116,196,118)',
    'ctd_drift_j':    'rgb(35,139,69)',
    'ctd_surface_j':  'rgb(199,233,192)',
    'iridium_j':      'rgb(230,85,13)',
    'gps_j':          'rgb(253,174,107)',
    'wims_j':         'rgb(117,107,177)',
    'maple_j':        'rgb(188,128,189)',
    'controller_j':   'rgb(99,99,99)',
    'self_discharge_j': 'rgb(205,205,205)',
    'storage_j':        'rgb(230,230,230)',
    'internal_res_j': 'rgb(150,150,150)',
    }

# RemainingCycles, PumpVoltageFallDive: EnergyModel

def WriteRemainingCyclesPlot(float_id, df, cycle_j, dpath_float, df_pump=None):
    """Write energy_remaining_cycles (see WriteEnergyPlots) from the 'energy' aggregate's positive
    dives df and their energy without storage cycle_j; return its figure metadata, or None when the
    pack energy is unknown. With the 'pump' aggregate df_pump, a falling pump voltage
    (PumpVoltageFallDive) is marked by a dashed line from that dive and noted in the title."""
    r = RemainingCycles(df, cycle_j)
    if r is None:
        return None
    r = r[np.isfinite(r['remaining_mid'])]
    if len(r) < 1:
        return None
    last = r.iloc[-1]
    pack = df['pack_type'].dropna().iloc[-1] if 'pack_type' in df.columns and df['pack_type'].notna().any() else ''
    pack = {'tadiran': 'Tadiran', 'saft': 'Saft'}.get(pack, pack)
    f_low, f_mid, f_high = ENERGY_USABLE_FRACTION
    title = '{}: Remaining Cycles: {:.0f} ({:.0f}–{:.0f})'.format(
        float_id, last['remaining_mid'], last['remaining_low'], last['remaining_high'])
    if np.isfinite(last['cycle_s']):
        t = [ last[k] * last['cycle_s'] for k in ('remaining_mid', 'remaining_low', 'remaining_high') ]
        if t[0] >= ENERGY_SECONDS_PER_YEAR:
            title += ', about {:.1f} years ({:.1f}–{:.1f})'.format(*[ x / ENERGY_SECONDS_PER_YEAR for x in t ])
        else:
            title += ', about {:.0f} days ({:.0f}–{:.0f})'.format(*[ x / 86400 for x in t ])
    fall = PumpVoltageFallDive(df_pump)
    if fall is not None:
        title += '. Pump voltage falling'
    # one short line: the PNG images keep only a 40 px top margin and are 780 px wide (small)
    sub = ('Used {:.0f}% of the {:.2f} MJ {}pack; {:.1f} kJ, {:.1f} days a cycle (last {} dives); '
           'range: usable {:.0f}–{:.0f}%, controller ±{:.0f}%').format(
        100 * last['used_frac'], last['nominal_j'] / 1e6, (pack + ' ') if pack else '', last['cycle_j'] / 1000,
        last['cycle_s'] / 86400 if np.isfinite(last['cycle_s']) else float('nan'), ENERGY_REMAINING_RECENT_DIVES,
        100 * f_low, 100 * f_high, 100 * ENERGY_CONTROLLER_UNCERTAINTY)
    band = 'rgba(31,119,180,0.18)'
    fig = go.Figure(layout=dict(
        showlegend=True,
        title=dict(text='{}<br><sup>{}</sup>'.format(title, sub)),
        xaxis=dict(title='Dive'),
        yaxis=dict(title='Remaining Cycles', rangemode='tozero'),
        hovermode='x',
        hoverlabel=dict(font=dict(family='Consolas, monospace', size=12)),
        plot_bgcolor='white',
        margin=dict(l=10, r=10, b=20, t=70, pad=4),
        ))
    # one hover label, on the estimate line, with the expected cycles and the range; the band
    # edges have none
    fig.add_trace(go.Scatter(x=r['dive'], y=r['remaining_high'], mode='lines', line=dict(width=0),
                             name='High', hoverinfo='skip', showlegend=False))
    fig.add_trace(go.Scatter(x=r['dive'], y=r['remaining_low'], mode='lines', line=dict(width=0),
                             fill='tonexty', fillcolor=band, name='Range', hoverinfo='skip'))
    fig.add_trace(go.Scatter(x=r['dive'], y=r['remaining_mid'], mode='lines',
                             line=dict(color='rgb(31,119,180)', width=2), name='Estimate',
                             customdata=np.column_stack([HoverStr(r['remaining_low'], '{:.0f}'),
                                                         HoverStr(r['remaining_high'], '{:.0f}')]),
                             hovertemplate='<br>'.join([
                                 'Dive <b>%{x}</b>',
                                 'expected = %{y:.0f} cycles',
                                 'min = %{customdata[0]} cycles',
                                 'max = %{customdata[1]} cycles',
                                 '<extra></extra>',
                                 ])))
    if fall is not None:
        dive, v0, v_last = fall
        warn = 'rgb(214,39,40)'
        fig.add_vline(x=dive, line=dict(color=warn, width=1.5, dash='dash'))
        right = dive > r['dive'].min() + 0.6 * (r['dive'].max() - r['dive'].min())   # label left of a late line
        fig.add_annotation(x=dive, y=1, yref='paper', xanchor='right' if right else 'left', yanchor='top',
                           xshift=-4 if right else 4, showarrow=False, align='right' if right else 'left',
                           font=dict(color=warn, size=12),
                           text='Pump voltage below {:.0f}% of early life<br>since dive {} ({:.1f} → {:.1f} V)'.format(
                               100 * ENERGY_VOLTAGE_FALL_FRACTION, dive, v0, v_last))
    return WritePlotImageFiles(
        id_str = 'energy_remaining_cycles',
        figure = fig,
        float_id = float_id,
        dpath_float = dpath_float,
        category = 'energy',
        size = 'figWideS',
        ts_pos = [1.00, -0.06],
        showlegend = True,
        )

def WriteEnergyPlots(float_id, float_aggregate_data, dpath_float, dives, max_dive):
    """Write the estimated energy use plot for one float; return its figure metadata.

    Takes the shared plot-group parameters and uses float_id, float_aggregate_data and
    dpath_float. Plots the 'energy' aggregate (EnergyEstimates), category 'energy', as
    energy_per_cycle: bars per dive stacked by component in ENERGY_COMPONENTS order, in kJ, with
    the dive total on its own line of the hover label and each component below it; the title
    gives the float total. And as energy_by_component: a one-row horizontal stacked bar
    (ShareBarFigure) of the float total by component over the same dives, parts of at least 5%
    labeled with the component and kJ. And as
    energy_remaining_cycles: after each dive, the cycles left if the float stays on its current
    mission, (usable energy - energy used so far, storage included) / energy per cycle, with the
    usable energy ENERGY_USABLE_FRACTION of the pack's nominal energy (pack_wh) and the energy per
    cycle the median of the last ENERGY_REMAINING_RECENT_DIVES dives; the range takes the low
    usable share with the controller energy +ENERGY_CONTROLLER_UNCERTAINTY and the high share with
    it -ENERGY_CONTROLLER_UNCERTAINTY. Written only when the pack is known.

    Returns the list of figure metadata dicts from WritePlotImageFiles, empty if there is no
    'energy' data. A failure is logged and swallowed unless --halt-on-error (-H) is given.
    """

    figs_meta = []
    df = float_aggregate_data.get('energy')
    if not isinstance(df, pd.DataFrame) or len(df) < 1:
        return figs_meta

    try:

        df = df[(df['dive'] > 0) & (df['total_j'] > 0)]   # dive 0 and the startup dives are left out
        if len(df) < 1:
            return figs_meta
        bar_total = df['total_j'] - df[[c for c in ENERGY_PIE_ONLY if c in df.columns]].sum(axis=1)
        fig = go.Figure(
            layout=dict(
                showlegend = True,
                title = dict(text='{}: Estimated Energy Use per Cycle, Total = {:,.1f} kJ'.format(
                    float_id, bar_total.sum() / 1000)),
                xaxis=dict(
                    title='Dive',
                    ),
                yaxis=dict(
                    title='Energy [kJ]',
                    rangemode='tozero',
                    ),
                bargap=0,
                barmode='stack',
                hoverlabel=dict(
                    font=dict(
                        family='Consolas, monospace',
                        size=12,
                        ),
                    ),
                hovermode='x unified',
                legend=dict(
                    title='Component',
                    traceorder='reversed',
                    ),
                plot_bgcolor='white',
                margin=dict(l=10,r=10,b=20,t=50,pad=4)
                )
            )
        for col, label in ENERGY_COMPONENTS:
            if col in ENERGY_PIE_ONLY or col not in df.columns or not (df[col] > 0).any():
                continue
            fig.add_trace(go.Bar(
                x=df['dive'].values,
                y=df[col].values / 1000,
                hovertemplate='%{y:.3f} kJ',
                name=label,
                marker=dict(
                    color=ENERGY_COLORS.get(col),
                    line=dict(color='rgb(255,255,255)', width=0.3),
                    ),
                ))

        # the dive total, as its own line of the hover label: invisible markers at the top of each bar
        fig.add_trace(go.Scatter(
            x=df['dive'].values,
            y=bar_total.values / 1000,
            mode='markers',
            marker=dict(size=0, opacity=0),
            hovertemplate='<b>%{y:.2f} kJ</b>',
            name='Total',
            showlegend=False,
            ))

        fig_meta = WritePlotImageFiles(
            id_str = 'energy_per_cycle',
            figure = fig,
            float_id = float_id,
            dpath_float = dpath_float,
            category = 'energy',
            size = 'figWideS',
            ts_pos = [1.00, -0.06],
            showlegend = True,
            )
        if fig_meta is not None:
            figs_meta.append(fig_meta)

        # one-row stacked bar of the float total by component, over the same dives
        parts = [ (label, df[col].sum() / 1000, ENERGY_COLORS.get(col)) for col, label in ENERGY_COMPONENTS
                  if col in df.columns and df[col].sum() > 0 ]
        total = sum(v for _, v, _ in parts)
        fig = ShareBarFigure(
            '{}: Estimated Total Energy<br><sup>{:,.1f} kJ in {} dives ({}–{})</sup>'.format(
                float_id, total, len(df), int(df['dive'].min()), int(df['dive'].max())),
            [ p[0] for p in parts ], [ p[1] for p in parts ], [ p[2] for p in parts ],
            [ '{}<br>{:,.1f} kJ'.format(l, v) for l, v, _ in parts ],
            [ '{:,.1f} kJ'.format(v) for _, v, _ in parts ])
        fig_meta = WritePlotImageFiles(
            id_str = 'energy_by_component',
            figure = fig,
            float_id = float_id,
            dpath_float = dpath_float,
            category = 'energy',
            size = 'figWideBar',
            ts_pos = [1.00, -0.06],
            showlegend = True,
            )
        if fig_meta is not None:
            figs_meta.append(fig_meta)

        # cycles left on the current mission, after each dive
        fig_meta = WriteRemainingCyclesPlot(float_id, df, bar_total, dpath_float,
                                            float_aggregate_data.get('pump'))
        if fig_meta is not None:
            figs_meta.append(fig_meta)

    except Exception as exc:
        errstr = 'Failed to generate energy plots for float {}'.format(float_id)
        if hasattr(args, 'halt') and args.halt:
            raise Exception(errstr)
        logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))

    return figs_meta


# ------------------------------------------------------------------------------------------------
# Buoyancy plots, from the buoyancy model fitted in the xmtps-control repository
# (bin/xmtps-buoyancy-model.py), with one set of parameters per float type
# ------------------------------------------------------------------------------------------------

# The buoyancy model of xmtps-control (report doc/latex/float.tex 'The float as a plant' and
# fit.tex; bin/SeekSim.py, bin/alamo_hull.py), with its bulk values per float type: volume, mass,
# drag area C_dA and pump flow q_p as the controller's priors (SeekSim.Float), hull compressibility
# the ALTO lab value per unit volume, 2.42e-6 1/dBar, for both types (K_REL_BULK), and thermal
# expansion 8.74e-5 V per K (the ballasting value). The ALAMO is the standard (RBR) hull.
BUOYANCY_GAMMA_H = 2.42e-6          # 1/dBar, hull compressibility per unit volume
BUOYANCY_ALPHA = 8.74e-5            # 1/K, bulk thermal expansion of the aluminium hull
BUOYANCY_MODEL = {                  # volume (mL), mass (kg), C_dA (m^2), pump flow (mL/min)
    'ALAMO': dict(volume = 9500.0,  mass = 9.76, cda = 0.039, q_p = 18.0),
    'ALTO':  dict(volume = 18300.0, mass = 18.9, cda = 0.070, q_p = 18.0),
    }
for _m in BUOYANCY_MODEL.values():
    _m.update(kappa = BUOYANCY_GAMMA_H * _m['volume'], beta = BUOYANCY_ALPHA * _m['volume'])
BUOYANCY_ALTO_MIN_SERIAL = 10000   # ALTO serial numbers start here
BUOYANCY_G = 9.80665            # m/s^2
BUOYANCY_T_REF = 10.0           # degC, reference temperature of the thermal-expansion term
BUOYANCY_MIN_PRES = 10.0        # dBar; shallower samples ride surface waves (as in the model fit)
BUOYANCY_MAX_SPEED = 1.0        # m/s; faster samples are implausible
BUOYANCY_MIN_DIVES = 5          # calibration dives needed for the neutral fall-pump time plots


def BuoyancyModel(float_id):
    """The bulk buoyancy model of a float's type (BUOYANCY_MODEL) and the type: ALTO from serial
    BUOYANCY_ALTO_MIN_SERIAL on, ALAMO below."""
    ftype = 'ALTO' if int(float_id) >= BUOYANCY_ALTO_MIN_SERIAL else 'ALAMO'
    return BUOYANCY_MODEL[ftype], ftype


def BuoyancyExcessVolume(rate, cda):
    """Excess volume dV (mL, + buoyant) from the vertical rate (aggregate 'rate': the upward
    speed in cm/s, - while sinking) under quadratic drag: 1/2 rho C_dA w|w| = g rho dV, so
    dV = C_dA w|w| / (2 g)."""
    w = np.asarray(rate, dtype = np.double) / 100.0                     # m/s, + up
    dv = cda * w * np.abs(w) / (2 * BUOYANCY_G) * 1e6
    return np.where(np.abs(w) <= BUOYANCY_MAX_SPEED, dv, np.nan)


def BuoyancyProfiles(df_profile):
    """Per-dive water columns from the aggregate 'profile' table: dive -> array of rows
    (pres, temp, rho), sorted by pressure, one row per pressure, rho the in-situ density."""
    out = {}
    if df_profile is None or len(df_profile) < 1:
        return out
    df = df_profile[['dive', 'pres', 'temp', 'dens']].apply(pd.to_numeric, errors = 'coerce').dropna()
    for dive, g in df.groupby('dive'):
        a = g.sort_values('pres').drop_duplicates('pres')[['pres', 'temp', 'dens']].values.astype(np.double)
        if len(a) >= 3:
            a[:, 2] += 1000.0
            out[int(dive)] = a
    return out


def BuoyancyNeutralOil(fit, prof, p):
    """Oil (mL, up to a constant) the float needs in its bladder to be neutral at pressure p in
    the water column prof (BuoyancyProfiles): m / rho(p) + kappa p - beta (T(p) - T_ref), from
    dV = dOil - kappa dp + beta dT + V (1 - rho_ref / rho) of the model."""
    T = np.interp(p, prof[:, 0], prof[:, 1])
    rho = np.interp(p, prof[:, 0], prof[:, 2])
    return fit['mass'] * 1e6 / rho + fit['kappa'] * p - fit['beta'] * (T - BUOYANCY_T_REF)


def BuoyancyFallPumps(float_aggregate_data):
    """Per dive (1 and later): the configured fall-pump pressure DSD (NaN if not reported), the
    fall pump's duration (the first pump record, which is always the fall pump), the number of
    seek pumps (the pump records between the fall pump and the deepest pump, which starts the
    ascent) and the park level reached (median of the middle half of the drift pressures), as in
    xmtps-control's xmtps-control-fleet.py. Returns a DataFrame (dive, dsd, t_fall, n_seek, level)."""
    df_pump = float_aggregate_data.get('pump')
    df_drift = float_aggregate_data.get('drift')
    df_mission = float_aggregate_data.get('mission')
    if df_pump is None or df_drift is None or len(df_pump) < 1:
        return pd.DataFrame(columns = ['dive', 'dsd', 't_fall', 'n_seek', 'level'])
    if df_mission is None:
        df_mission = pd.DataFrame(columns = ['dive'])
    # The fall-pump pressure of each dive's mission phase: DSD<MPS>, MPS the phase the dive ran in
    # (as reported in its mission configuration; DSD0, DSD1, DSD2 are the phases' fall-pump
    # pressures), else DSD0, else DSD for firmware without phases
    dsd = {}
    for _, m in df_mission.iterrows():
        mps = pd.to_numeric(m['MPS'], errors = 'coerce') if 'MPS' in m else np.nan
        keys = (['DSD{:d}'.format(int(mps))] if pd.notna(mps) and 0 <= mps <= 9 else []) + ['DSD0', 'DSD']
        v = next((pd.to_numeric(m[k], errors = 'coerce') for k in keys if k in m and pd.notna(pd.to_numeric(m[k], errors = 'coerce'))), None)
        if v is not None and 0 < v < 3000:
            dsd[int(m['dive'])] = float(v)
    pumps = df_pump[['dive', 'pres', 'time']].apply(pd.to_numeric, errors = 'coerce')
    drift = df_drift[['dive', 'pres']].apply(pd.to_numeric, errors = 'coerce').astype(np.double).dropna()   # float, also when empty
    rows = []
    last_dsd = None
    for dive in sorted(int(d) for d in pumps['dive'].dropna().unique() if d >= 1):
        last_dsd = dsd.get(dive, last_dsd)          # the configuration of the last dive that sent it
        p = pumps[pumps['dive'] == dive]
        prs, tms = p['pres'].values, p['time'].values
        if len(prs) < 1 or not np.isfinite(prs).any() or not np.isfinite(tms[0]):
            continue
        k = int(np.nanargmax(prs))
        n_seek = k - 1                              # the first pump is the fall pump
        d = drift[drift['dive'] == dive]['pres'].values
        d = np.sort(d[np.isfinite(d)])
        level = float(np.median(d[len(d) // 4: len(d) - len(d) // 4])) if len(d) > 8 else np.nan
        rows.append(dict(dive = dive, dsd = np.nan if last_dsd is None else last_dsd, t_fall = float(tms[0]),
                         n_seek = n_seek, level = level))
    return pd.DataFrame(rows, columns = ['dive', 'dsd', 't_fall', 'n_seek', 'level'])


def WriteBuoyancyPlots(float_id, float_aggregate_data, dpath_float, dives, max_dive):
    """Write the buoyancy plots of a float, from the bulk buoyancy model of its type (BuoyancyModel).

    Takes the shared plot-group parameters (float_id, float_aggregate_data, dpath_float, dives,
    max_dive).

    - buoyancy_descent, buoyancy_ascent (categories 'descent', 'ascent'): the float's excess
      volume dV over the descent and the ascent, from each sample's vertical rate and the fitted
      drag area (BuoyancyExcessVolume), one line per dive against the time since the phase began;
      buoyancy_<phase>_v_pres, the same against pressure; buoyancy_<phase>_avg, its per-dive
      min./max., ±1σ and mean, drawn as the other *_avg plots.
    - neutral_pump_time (category 'pump'): pressure against the fall-pump time (at DSD) that would
      make the float neutral there: t(p) = 60 (C + oil(p)) / q_p(DSD), with oil(p) from the latest
      full-depth profile and the type's hull compressibility, thermal expansion and mass
      (BuoyancyNeutralOil) and q_p the type's pump flow at DSD. The constant C is calibrated on
      the dives that reached their park level with the fall pump alone (no seek pumps), each with
      its own profile at its level; the band is ±1 robust standard deviation of those dives' C.
      Those dives are marked at their park level and fall-pump time.
    - neutral_pump_time_fit (category 'pump'): for the same dives, the predicted fall-pump time
      against the time used, with the 1:1 line.
    - neutral_pump_time_error (category 'pump'): for the same dives, the time predicted for the
      level reached minus the time used; a drift over the mission shows a change in the float's
      buoyancy (oil, mass) that one constant C does not follow.

    Returns the list of figure metadata dicts from WritePlotImageFiles. A failure is logged and swallowed unless --halt-on-error (-H) is given.
    """
    figs_meta = []
    fit, ftype = BuoyancyModel(float_id)
    figs = dict()
    fig_size = dict()
    hoverlabel = dict(font = dict(family = 'Consolas, monospace', size = 14))
    margin = dict(l = 10, r = 10, b = 20, t = 50, pad = 4)

    try:
        colors = [colorsys.hsv_to_rgb(x*.666/((len(dives)-1) or 1), .8, 1) for x in range(len(dives))][::-1]
        colors = ['rgb'+str(tuple([round(255*y/5)*5 for y in x])) for x in colors]
        colors[len(dives)-1] = 'rgb(0,0,0)'
        color_of = { int(d): colors[k] for k, d in enumerate(dives) }

        # Excess volume over the descent and the ascent
        for key, label, phase, min_unit in (('descent', 'Descent', 'Descent', 60.0), ('ascent', 'Ascent', 'Ascent', 60.0)):
            df = float_aggregate_data.get(key)
            if df is None or len(df) < 1:
                continue
            df = df[['dive', 'pres', 'dt_str', 'dt_ref_delta_sec', 'rate']].copy()
            for c in ('dive', 'pres', 'dt_ref_delta_sec', 'rate'):
                df[c] = pd.to_numeric(df[c], errors = 'coerce')
            df = df[(df['dive'] >= 0) & (df['pres'] >= BUOYANCY_MIN_PRES)]
            df['dv'] = BuoyancyExcessVolume(df['rate'].values, fit['cda'])
            df = df[np.isfinite(df['dv']) & np.isfinite(df['dt_ref_delta_sec'])]
            if len(df) < 3:
                continue
            df['dt_min'] = df['dt_ref_delta_sec'] / min_unit
            fid = 'buoyancy_' + key
            dv_range = FixedRange(PaddedRange(df['dv'], (1, 99), 0.05, 0))
            fig = go.Figure(layout = dict(
                title = dict(text = '{}: {} Buoyancy Estimate'.format(float_id, label)),
                xaxis = dict(title = 'Time [minutes]', **FixedRange(PaddedRange(df['dt_min'], (0, 99), 0.02, 0, zero = True))),
                yaxis = dict(title = 'Excess Volume, δV [mL]', **dv_range),
                hoverlabel = hoverlabel, legend = dict(title = 'Dive'), plot_bgcolor = 'white', margin = margin))
            fig.add_shape(type = 'line', xref = 'paper', x0 = 0, x1 = 1, y0 = 0, y1 = 0, layer = 'below',
                          line = dict(color = 'rgb(222,222,222)', width = 1.5, dash = 'dash'))
            fig_p = go.Figure(layout = dict(
                title = dict(text = '{}: {} Buoyancy Estimate vs. Pressure'.format(float_id, label)),
                xaxis = dict(title = 'Excess Volume, δV [mL]', **dv_range),
                yaxis = dict(title = 'Pressure [dBar]', autorange = False, range = [round(float(np.nanmax(df['pres'])) + 10), 0]),
                hoverlabel = hoverlabel, legend = dict(title = 'Dive'), plot_bgcolor = 'white', margin = margin))
            fig_p.add_shape(type = 'line', yref = 'paper', y0 = 0, y1 = 1, x0 = 0, x1 = 0, layer = 'below',
                            line = dict(color = 'rgb(222,222,222)', width = 1.5, dash = 'dash'))
            hover = [
                'Dive <b>{}</b>: ' + phase,
                '%{customdata[0]|%Y-%m-%d %H:%M:%S}Z',
                'Δt = %{customdata[3]} min',
                'p = %{customdata[1]} dBar',
                'δV = %{customdata[4]} mL',
                'w = %{customdata[2]} cm s<sup>−1</sup>',
                '<extra></extra>',
                ]
            for dive in dives:
                d = df[df['dive'] == dive]
                if len(d) < 2:
                    continue
                cd = np.stack((d['dt_str'].values, HoverStr(d['pres'], '{:.1f}'), HoverStr(d['rate'], '{:.1f}'),
                               HoverStr(d['dt_min'], '{:.1f}'), HoverStr(d['dv'], '{:.1f}')), -1)
                line = dict(color = color_of.get(int(dive), 'rgb(128,128,128)'), width = 2 if dive == dives[-1] else 1.2)
                ht = '<br>'.join(hover).replace('{}', '{}'.format(dive), 1)
                fig.add_trace(go.Scatter(x = np.round(d['dt_min'].values, 2), y = np.round(d['dv'].values, 2),
                                         customdata = cd, hovertemplate = ht, line = line, mode = 'lines', name = '{}'.format(dive)))
                fig_p.add_trace(go.Scatter(x = np.round(d['dv'].values, 2), y = np.round(d['pres'].values, 1),
                                           customdata = cd, hovertemplate = ht, line = line, mode = 'lines', name = '{}'.format(dive)))
            figs[fid] = (fig, key)
            fig_size[fid] = 'fig'
            figs[fid + '_v_pres'] = (fig_p, key)
            fig_size[fid + '_v_pres'] = 'fig'

            # Per-dive statistics of dV, drawn as the other *_avg plots: min./max. and ±1σ segments
            # and the mean
            g = df.groupby('dive')['dv']
            st = pd.DataFrame(dict(vmin = g.min(), vmax = g.max(), mean = g.mean(), std = g.std(), n = g.count()))
            st = st[st['n'] >= 2]
            if len(st):
                dv_ = st.index.values.astype(np.double)
                vmin, vmax, mean, std = (st[c].values for c in ('vmin', 'vmax', 'mean', 'std'))
                seg = lambda lo, hi: dict(x = np.vstack((dv_, dv_, [np.nan] * len(dv_))).flatten('F'),
                                          y = np.round(np.vstack((lo, hi, [np.nan] * len(dv_))).flatten('F'), 2))
                fig_a = go.Figure(layout = dict(
                    title = dict(text = '{}: Average {} Buoyancy Estimate'.format(float_id, label)),
                    xaxis = dict(title = 'Dive'),
                    yaxis = dict(title = 'Excess Volume, δV [mL]', **FixedRange(PaddedRange(np.concatenate([vmin, vmax]), (1, 99), 0.05, 0))),
                    hoverlabel = hoverlabel, hovermode = 'x', plot_bgcolor = 'white', margin = margin))
                fig_a.add_shape(type = 'line', xref = 'paper', x0 = 0, x1 = 1, y0 = 0, y1 = 0, layer = 'below',
                                line = dict(color = 'rgb(222,222,222)', width = 1.5, dash = 'dash'))
                fig_a.add_trace(go.Scatter(**seg(vmin, vmax), mode = 'lines', name = 'min./max.', hoverinfo = 'none',
                                           line = dict(color = 'rgb(194,204,204)', width = 1.5)))
                fig_a.add_trace(go.Scatter(**seg(np.maximum(mean - np.nan_to_num(std), vmin), np.minimum(mean + np.nan_to_num(std), vmax)),
                                           mode = 'lines', name = '±1σ', hoverinfo = 'none',
                                           line = dict(color = 'rgb(123,123,123)', width = 1.5)))
                fig_a.add_trace(go.Scatter(
                    x = dv_, y = np.round(mean, 2), mode = 'lines', name = 'mean',
                    customdata = np.stack((HoverStr(vmin, '{:.1f}'), HoverStr(vmax, '{:.1f}'), HoverStr(std, '{:.1f}')), -1),
                    hovertemplate = '<br>'.join([
                        'Dive <b>%{x}</b>: ' + phase,
                        'min = %{customdata[0]} mL',
                        'mean = %{y:.1f} mL',
                        'max = %{customdata[1]} mL',
                        'σ = %{customdata[2]} mL',
                        '<extra></extra>',
                        ]),
                    line = dict(color = 'rgb(0,0,0)', width = 1.2)))
                figs[fid + '_avg'] = (fig_a, key)
                fig_size[fid + '_avg'] = 'fig2'

        # Fall-pump time for neutral buoyancy
        prof = BuoyancyProfiles(float_aggregate_data.get('profile'))
        fp = BuoyancyFallPumps(float_aggregate_data).astype(np.double)   # float columns, also when empty
        cal = fp[(fp['n_seek'] == 0) & np.isfinite(fp['t_fall']) & np.isfinite(fp['level'])]
        cal = cal[[int(d) in prof and lv <= prof[int(d)][-1, 0] + 20 for d, lv in zip(cal['dive'], cal['level'])]]
        if len(cal) >= BUOYANCY_MIN_DIVES and len(prof):
            dsd = float(np.nanmedian(cal['dsd'])) if np.isfinite(cal['dsd']).any() else np.nan
            q = fit['q_p']                    # mL/min, nearly independent of pressure
            c_i = np.array([q * t / 60 - BuoyancyNeutralOil(fit, prof[int(d)], lv)
                            for d, t, lv in zip(cal['dive'], cal['t_fall'], cal['level'])])
            c = float(np.median(c_i))
            c_sd = float(1.4826 * np.median(np.abs(c_i - c)))
            deepest = max(a[-1, 0] for a in prof.values())
            pdive = max(d for d, a in prof.items() if a[-1, 0] >= 0.9 * deepest)
            pl = prof[pdive]
            p = np.linspace(BUOYANCY_MIN_PRES, pl[-1, 0], 200)
            t = 60 * (c + BuoyancyNeutralOil(fit, pl, p)) / q
            tb = 60 * c_sd / q
            pred = np.array([60 * (c + BuoyancyNeutralOil(fit, prof[int(d)], lv)) / q for d, lv in zip(cal['dive'], cal['level'])])
            used = cal['t_fall'].values
            cdive = cal['dive'].values.astype(int)
            mcol = [color_of.get(int(d), 'rgb(128,128,128)') for d in cdive]
            pmax = float(max(pl[-1, 0], np.nanmax(cal['level'])))
            tmax = float(np.nanmax(np.concatenate([t + tb, used])))

            fig = go.Figure(layout = dict(
                title = dict(text = '{}: Neutral Fall Pump Time Estimate'.format(float_id)),
                xaxis = dict(title = ('Fall Pump Time at DSD = {:.0f} dBar [seconds]'.format(dsd) if np.isfinite(dsd) else 'Fall Pump Time [seconds]'), autorange = False, range = [0, round(tmax * 1.05 + 5, -1)]),
                yaxis = dict(title = 'Pressure [dBar]', autorange = False, range = [round(pmax + 10), 0]),
                hoverlabel = hoverlabel, hovermode = 'closest', legend = dict(title = ''), plot_bgcolor = 'white', margin = margin))
            fig.add_trace(go.Scatter(x = np.round(t + tb, 1), y = np.round(p, 1), mode = 'lines', line = dict(width = 0),
                                     hoverinfo = 'skip', showlegend = False))
            fig.add_trace(go.Scatter(x = np.round(t - tb, 1), y = np.round(p, 1), mode = 'lines', line = dict(width = 0),
                                     fill = 'tonextx', fillcolor = 'rgba(31,119,180,0.18)', hoverinfo = 'skip', name = '±1σ'))
            fig.add_trace(go.Scatter(
                x = np.round(t, 1), y = np.round(p, 1), mode = 'lines',
                line = dict(color = 'rgb(31,119,180)', width = 2),
                hovertemplate = '<br>'.join([
                    'Neutral, profile of dive <b>{}</b>'.format(pdive),
                    'p = %{y:.1f} dBar',
                    't = %{x:.0f} s (fall pump)',
                    '<extra></extra>',
                    ]),
                name = 'neutral (dive {} profile)'.format(pdive)))
            fig.add_trace(go.Scatter(
                x = used, y = np.round(cal['level'].values, 1), mode = 'markers',
                customdata = np.stack((cdive, HoverStr(pred, '{:.0f}')), -1),
                hovertemplate = '<br>'.join([
                    'Dive <b>%{customdata[0]}</b>: Park/Drift',
                    'p = %{y:.1f} dBar (park level reached)',
                    't = %{x:.0f} s (fall pump used)',
                    't = %{customdata[1]} s (predicted)',
                    '<extra></extra>',
                    ]),
                marker = dict(color = mcol, size = 8, opacity = 0.7, line = dict(color = 'rgb(0,0,0)', width = 0.3)),
                name = 'dives without seek pumps'))
            figs['neutral_pump_time'] = (fig, 'pump')
            fig_size['neutral_pump_time'] = 'fig'

            # Predicted against used fall-pump time, with the 1:1 line
            lim = [0, round(float(np.nanmax(np.concatenate([pred, used]))) * 1.05 + 5, -1)]
            err = pred - used
            fig = go.Figure(layout = dict(
                title = dict(text = '{}: Neutral Fall Pump Time Estimate, Fit<br><sup>{} dives without seek pumps: median |error| {:.0f} s, rms {:.0f} s</sup>'.format(
                    float_id, len(err), np.median(np.abs(err)), np.sqrt(np.mean(err ** 2)))),
                xaxis = dict(title = 'Fall Pump Time Used [seconds]', autorange = False, range = lim),
                yaxis = dict(title = 'Fall Pump Time Predicted [seconds]', autorange = False, range = lim),
                hoverlabel = hoverlabel, hovermode = 'closest', showlegend = False, plot_bgcolor = 'white',
                margin = dict(l = 10, r = 10, b = 20, t = 70, pad = 4)))
            fig.add_shape(type = 'line', x0 = lim[0], y0 = lim[0], x1 = lim[1], y1 = lim[1], layer = 'below',
                          line = dict(color = 'rgb(150,150,150)', width = 1, dash = 'dash'))
            fig.add_trace(go.Scatter(
                x = used, y = np.round(pred, 1), mode = 'markers',
                customdata = np.stack((cdive, HoverStr(cal['level'], '{:.1f}'), HoverStr(err, '{:+.0f}')), -1),
                hovertemplate = '<br>'.join([
                    'Dive <b>%{customdata[0]}</b>: Park/Drift',
                    'p = %{customdata[1]} dBar (park level reached)',
                    't = %{x:.0f} s (fall pump used)',
                    't = %{y:.0f} s (predicted)',
                    'error = %{customdata[2]} s',
                    '<extra></extra>',
                    ]),
                marker = dict(color = mcol, size = 8, opacity = 0.7, line = dict(color = 'rgb(0,0,0)', width = 0.3))))
            figs['neutral_pump_time_fit'] = (fig, 'pump')
            fig_size['neutral_pump_time_fit'] = 'fig'

            err = pred - used
            rng = PaddedRange(np.append(err, [-5, 5]), (1, 99), 0.1, 0)
            fig = go.Figure(layout = dict(
                title = dict(text = '{}: Neutral Fall Pump Time Estimate, Error<br><sup>{} dives without seek pumps: median |error| {:.0f} s, rms {:.0f} s</sup>'.format(
                    float_id, len(err), np.median(np.abs(err)), np.sqrt(np.mean(err ** 2)))),
                xaxis = dict(title = 'Dive'),
                yaxis = dict(title = 'Predicted − Used [seconds]', **FixedRange(rng)),
                hoverlabel = hoverlabel, hovermode = 'closest', showlegend = False, plot_bgcolor = 'white',
                margin = dict(l = 10, r = 10, b = 20, t = 70, pad = 4)))
            fig.add_shape(type = 'line', xref = 'paper', x0 = 0, x1 = 1, y0 = 0, y1 = 0, layer = 'below',
                          line = dict(color = 'rgb(222,222,222)', width = 1.5, dash = 'dash'))
            fig.add_trace(go.Scatter(
                x = cdive, y = np.round(err, 1), mode = 'markers',
                customdata = np.stack((HoverStr(used, '{:.0f}'), HoverStr(pred, '{:.0f}'), HoverStr(cal['level'], '{:.1f}')), -1),
                hovertemplate = '<br>'.join([
                    'Dive <b>%{x}</b>: Park/Drift',
                    'p = %{customdata[2]} dBar (park level reached)',
                    't = %{customdata[0]} s (fall pump used)',
                    't = %{customdata[1]} s (predicted)',
                    'error = %{y:+.0f} s',
                    '<extra></extra>',
                    ]),
                marker = dict(color = mcol, size = 8, opacity = 0.7, line = dict(color = 'rgb(0,0,0)', width = 0.3))))
            figs['neutral_pump_time_error'] = (fig, 'pump')
            fig_size['neutral_pump_time_error'] = 'figWideXS'

        for fid, (fig, category) in figs.items():
            fig_meta = WritePlotImageFiles(
                id_str = fid,
                figure = fig,
                float_id = float_id,
                dpath_float = dpath_float,
                category = category,
                size = fig_size.get(fid, 'fig'),
                showlegend = fid not in ('neutral_pump_time_error', 'neutral_pump_time_fit'),
                )
            if fig_meta:
                figs_meta.append(fig_meta)

    except Exception as exc:
        errstr = 'Failed to generate buoyancy plots for float {}'.format(float_id)
        if hasattr(args, 'halt') and args.halt:
            raise Exception(errstr)
        logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))

    return figs_meta


PLOT_WRITERS = [
    WriteGeoPlots,
    WriteSubmergedDisplacementPlots,
    WriteSurfaceDisplacementPlots,
    WriteTrajectoryPlots,
    WriteCycleTimingPlots,
    WriteProfilePlots,
    WriteContourPlots,
    WriteAscentPlots,
    WriteDescentPlots,
    WriteDriftPlots,
    WritePumpPlots,
    WriteAirPumpPlots,
    WriteEngineeringPlots,
    WriteBuoyancyPlots,
    WriteSurfacePlots,
    WriteSatcomPlots,
    WriteWavePlots,
    WriteMicrostructurePlots,
    WriteEnergyPlots,
    ]


def WritePlotFiles():
    """Write the plot files and index.html page of each float in float_aggregate_map.

    For each float with SBD messages, creates <plots>/<id>/ (--plots, -p) if needed and calls each
    plot-group function in PLOT_WRITERS with the float's id, aggregate data, plot directory, the
    sorted dive numbers of its SBD messages and the largest of them. The returned figure metadata
    (paths reduced to file names, titles without their "<id>: " prefix) is stored by id_str in
    float_aggregate_data['figures'], then WriteHtmlFile writes the index page. A failure for a
    float, or a missing plot directory, is logged and swallowed unless --halt-on-error (-H) is
    given.
    """
    
    global float_aggregate_map
    
    try:
        
        # Check output directory:
        
        if not hasattr(args, 'plot_output'):
            raise Exception('Plot output directory not specified.')
        dpath_out = re.sub('\\\\', '/', args.plot_output)
        if not os.path.isdir(dpath_out):
            raise Exception('Plot output directory not found: ' + dpath_out)
            
        # Iterate over float aggregate data
        
        for float_id in float_aggregate_map.keys():
            
            logger.info('Writing plot files for float {:04d}...'.format(float_id))
            t_float_start = time.monotonic()

            try:
                
                figs_meta = []
            
                # Check aggregate data object
                    
                float_aggregate_data = float_aggregate_map[float_id]
                if not 'id' in float_aggregate_data:
                    logger.error('Invalid aggregate data object, no \'id\'.')
                    continue
                if not hasattr(float_aggregate_data['id'], 'whoi'):
                    logger.error('Invalid aggregate data object, no \'id.whoi\'.')
                    continue
                
                # Check if dive data is available
                
                dives = sorted([*{*float_aggregate_data['sbd'].dive}])
                if len(dives) < 1:
                    logger.debug('No dive data for float {}.'.format(float_id))
                    continue
                max_dive = np.max(dives)
                
                
                # Generate path
                
                dpath_float = re.sub('\\\\', '/', os.path.join(args.plot_output, '{}'.format(float_aggregate_data['id'].whoi)))
                
                if not os.path.isdir(dpath_float):
                    if os.path.exists(dpath_float): 
                        raise Exception('Invalid path: \'' + dpath_float + '\'')
                    else:
                        logger.warning('Creating directory: \'' + dpath_float + '\'')
                        os.makedirs(dpath_float)
                        

                        
                # Write plots, one function per plot group
                
                for write_plots in PLOT_WRITERS:
                    t_group = time.monotonic()
                    try:
                        new_meta = write_plots(float_id, float_aggregate_data, dpath_float, dives, max_dive)
                    except BaseException:
                        # Drop the images this group queued, or the next float's flush renders them
                        image_queue.clear()
                        raise
                    # Write this group's PNG images in one batch; drop figures whose images failed
                    FlushImageQueue()
                    new_meta = [m for m in new_meta if not m.get('failed')]
                    figs_meta += new_meta
                    logger.debug('Float {}: {} wrote {} figures in {:.1f} s'.format(
                        float_id, write_plots.__name__, len(new_meta), time.monotonic() - t_group))
                
                # Save figure metadata
                
                figs_meta_dict = dict()
                for fig_meta in figs_meta:
                    # fig_meta['fpath_json'] = re.sub('.*/', '', fig_meta['fpath_json']) 
                    fig_meta['fpath_html']              = re.sub('.*/', '', fig_meta['fpath_html']) 
                    fig_meta['fpath_img']               = re.sub('.*/', '', fig_meta['fpath_img']) 
                    fig_meta['fpath_img_small']         = re.sub('.*/', '', fig_meta['fpath_img_small']) 
                    fig_meta['fpath_img_thumb']         = re.sub('.*/', '', fig_meta['fpath_img_thumb']) 
                    fig_meta['fpath_svg']               = re.sub('.*/', '', fig_meta['fpath_svg']) 
                    fig_meta['fpath_svg_small']         = re.sub('.*/', '', fig_meta['fpath_svg_small']) 
                    # only the leading "<id>: ": a greedy '.*: ' also cut titles with a later ': '
                    fig_meta['title']                   = re.sub(r'^\s*\d+: ', '', fig_meta['title'] or '', count=1)
                    figs_meta_dict[fig_meta['id_str']]  = fig_meta
                    
                float_aggregate_data['figures'] = figs_meta_dict
                
                # Save float aggregate data to map:

                # float_aggregate_map[float_id] = float_aggregate_data
                
                
                
                # Write HTML file
                    
                WriteHtmlFile(float_id, time.monotonic() - t_float_start)
              

                    

                  
            except Exception as exc:
                errstr = 'Failed to write plot files for float {}'.format(float_id)
                if hasattr(args, 'halt') and args.halt:
                    raise Exception(errstr)
                logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
           
    except Exception as exc:
        
        errstr = 'Failed to write plot files'
        if hasattr(args, 'halt') and args.halt:
            raise Exception(errstr)
        logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))

def HoverTime(dt_str, seconds = True):
    """Format an ISO time string (YYYY-MM-DDThh:mm:ss...) for hover text: 'YYYY-MM-DD hh:mm:ssZ', or
    'YYYY-MM-DD hh:mmZ' with seconds = False for times taken from GPS fixes, which have no seconds
    (plot-style-guide.md, section 1). Returns '-' for an empty or missing time."""
    if not isinstance(dt_str, str) or len(dt_str) < 16:
        return '-'
    return dt_str[0:10] + ' ' + dt_str[11:19 if seconds else 16] + 'Z'


def IntegerDiveTicks(figure):
    """Give every axis titled 'Dive' whole-number ticks and, if it has none, a range of whole dives.

    Over a short dive range Plotly's automatic ticks fall on halves (0, 0.5, 1, ...). For each
    cartesian axis whose title is 'Dive' (and that is not a date axis), the span is taken from its
    fixed range, or else from the finite numeric x (or y) values of the traces on it; date and
    text values are ignored. An axis without a fixed range gets [first - 0.5, last + 0.5] over
    whole dives, so the first and last bars are drawn whole (plot-style-guide.md, 4.4). A span up
    to 10 dives gets a tick on every dive, up to 20 every second dive; longer spans keep Plotly's
    ticks, which are then whole numbers. Tick labels are formatted as integers ('d') whenever the
    axis holds dive numbers.
    """
    for name in [ k for k in figure.layout.to_plotly_json().keys() if re.fullmatch(r'[xy]axis\d*', k) ]:
        axis = figure.layout[name]
        if axis.title is None or (axis.title.text or '').strip() != 'Dive' or axis.type in ('date', 'category', 'log'):
            continue
        ref = name[0] + name[5:]                      # 'xaxis2' -> 'x2'
        lo = hi = None
        fixed = axis.range is not None and len(axis.range) == 2 and None not in axis.range
        if fixed:
            lo, hi = sorted(float(v) for v in axis.range)
        else:
            values = []
            for trace in figure.data:
                if (getattr(trace, name[0] + 'axis', None) or name[0]) != ref:
                    continue
                v = getattr(trace, name[0], None)
                if v is None:
                    continue
                v = np.asarray(v)
                if v.dtype.kind not in 'iuf':
                    if v.dtype.kind != 'O':
                        continue                      # dates, strings
                    try:
                        v = v.astype(np.double)       # numbers with None gaps
                    except (TypeError, ValueError):
                        continue
                v = v.astype(np.double)
                values.append(v[np.isfinite(v)])
            values = np.concatenate(values) if values else np.array([])
            if len(values):
                lo, hi = float(values.min()), float(values.max())
        if lo is None:
            continue
        axis.tickformat = 'd'
        if not fixed:
            lo, hi = np.floor(lo) - 0.5, np.ceil(hi) + 0.5
            axis.update(autorange = False, range = [lo, hi])
        span = hi - lo
        if span <= 11:
            axis.update(tickmode = 'linear', tick0 = 0, dtick = 1)
        elif span <= 21:
            axis.update(tickmode = 'linear', tick0 = 0, dtick = 2)


DENSE_BAR_COUNT = 100   # bars per trace from which a bar chart has no gaps between bars
BAR_GAP = 0.2           # the gap between bars (fraction of their spacing) of a chart with fewer bars

def SolidBars(figure):
    """Draw the figure's bars without outlines (every bar trace). A vertical bar chart with fewer
    than DENSE_BAR_COUNT bars per trace (e.g. one per dive) gets gaps of BAR_GAP between its bars,
    so that they stay apart without outlines; one with more has none, since at a few pixels per
    bar gaps (and outlines) alias into striations, in the PNG images and in the HTML plot."""
    bars = [t for t in figure.data if t.type == 'bar']
    for t in bars:
        t.update(marker_line_width = 0)
    counts = [len(t.x) for t in bars if t.orientation != 'h' and t.x is not None]
    if counts:
        gap = BAR_GAP if max(counts) < DENSE_BAR_COUNT else 0
        figure.update_layout(bargap = gap, bargroupgap = 0)


def WritePlotImageFiles(
        id_str, 
        figure, 
        float_id, 
        dpath_float = None, 
        category = 'uncategorized', 
        size = 'fig',
        ts_pos = [1, -.06],
        showlegend = True,
        static_bare = False
        ):
    """Write one figure as interactive HTML, PNG, small PNG and thumbnail files.

    Writes <dpath_float>/<float_id>_<id_str>.html (Plotly from the CDN, at the html_width and
    html_height of opts[size]; None lets the plot fill the page) now, and queues the PNG images
    for FlushImageQueue, which WritePlotFiles calls after each plot group: <float_id>_<id_str>
    _small.png (small_width x small_height, without the legend), <float_id>_<id_str>_thumb.png
    (the small image reduced to the figThumb width) and <float_id>_<id_str>.png (width x height,
    without the legend). The figure's layout is changed in place; the queue holds a snapshot of
    it. With --display-figures (-D) the figure is also shown in the browser.

    Args:
        id_str: Figure id, used in the file names and as the key of the figure metadata.
        figure: Plotly figure; its title text becomes the metadata title.
        float_id: WHOI id of the float, used in the file names.
        dpath_float: Directory to write to; if None or empty, <plots>/<float_id> (created if
            needed).
        category: Category shown in the figure table of index.html.
        size: Key of opts giving the image sizes (e.g. 'fig', 'figWide', 'figWideL').
        ts_pos: Position for a timestamp annotation; currently unused.
        showlegend: Whether the HTML plot shows the legend (the PNG images never do).
        static_bare: If true, the PNG images also leave out the color bars and the axis tick
            labels and titles (the HTML plot keeps them).

    Returns:
        The figure metadata dict (id_str, dt_str, title, category, size and the fpath_* paths; the
        fpath_svg* paths are set but no SVG files are written). FlushImageQueue adds the size_*
        file sizes in bytes and removes the --strip-path regex from the paths once the images are
        written, or sets 'failed'. None if the HTML file could not be written (logged, or raised
        with --halt-on-error, -H).
    """
    try: 
        
        SolidBars(figure)

        if dpath_float is None or len(dpath_float) < 1:
            
            # Generate path
                
            dpath_float = os.path.join(args.plot_output, '{}'.format(float_id))
            dpath_float = re.sub('\\\\', '/', dpath_float)
            
            if not os.path.isdir(dpath_float):
                if os.path.exists(dpath_float): 
                    raise Exception('Invalid path: \'' + dpath_float + '\'')
                else:
                    logger.warning('Creating directory: \'' + dpath_float + '\'')
                    os.makedirs(dpath_float)
        
        # Generate metadata
        
        fig_meta = dict(
            id_str = id_str,
            dt_str = datetime.datetime.now(datetime.UTC).isoformat()[:16] + 'Z',
            title = figure.layout.title.text,
            category = category,
            fpath = re.sub('\\\\', '/', os.path.join(dpath_float, '{}_{}'.format(float_id, id_str))),
            fpath_html = '',
            fpath_img = '',
            fpath_img_small = '',
            size = size,
            )
        
        logger.debug('Writing plot files: ' + fig_meta['fpath'])
        
        # fig_meta['fpath_json'] = fig_meta['fpath'] + '.json'        
        fig_meta['fpath_html'] = fig_meta['fpath'] + '.html'
        fig_meta['fpath_img'] = fig_meta['fpath'] + '.png'
        fig_meta['fpath_img_small'] = fig_meta['fpath'] + '_small.png'
        fig_meta['fpath_svg'] = fig_meta['fpath'] + '.svg'
        fig_meta['fpath_svg_small'] = fig_meta['fpath'] + '_small.svg'
        fig_meta['fpath_img_thumb'] = fig_meta['fpath'] + '_thumb.png'
        
        # Dive-number axes: whole-number ticks only (Plotly picks 0.5 steps over a few dives)

        IntegerDiveTicks(figure)

        # Write HTML file

        figure.update_layout(
            showlegend=showlegend,
            height=opts[size]['html_height'],
            width=opts[size]['html_width'],
            # height=None,
            # width=None,
            )

        try:
            with open(fig_meta['fpath_html'], 'w', encoding='utf-8') as file:
            
                figure.write_html(
                    file, 
                    include_plotlyjs='cdn',
                    config=dict(
                        # scrollZoom = False,
                        displaylogo = False,
                        # autosizable = True,
                        modeBarButtonsToRemove = [ 'select2d', 'lasso2d' ]
                        )
                    )
            # figs[fig].write_html(fig_meta['fpath_html'])
        except Exception as exc:
            errstr = 'Failed to write file: ' + fig_meta['fpath_html']
            if hasattr(args, 'halt') and args.halt:
                raise Exception(errstr)
            logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
            return None
                

        # Queue the small and full-size PNG images; FlushImageQueue writes them (and the thumbnail
        # and file sizes) once the plot group is done. Both images use the same layout (no
        # legend, the small margins) and differ only in size, so one snapshot of the figure
        # serves both.

        if static_bare:
            for trace_type in ('heatmap', 'contour'):
                figure.update_traces(showscale=False, selector=dict(type=trace_type))
            figure.update_xaxes(showticklabels=False, ticks='', title_text='')
            figure.update_yaxes(showticklabels=False, ticks='', title_text='')

        figure.update_layout(
            showlegend=False,
            # title_font_size=12,
            height=opts[size]['small_height'],
            width=opts[size]['small_width'],
            margin=opts[size]['margin'],
            )
        snapshot = figure.to_dict()
        image_queue.append(dict(fig_meta = fig_meta, figure = snapshot, size = size))

        if hasattr(args, 'display') and  args.display:
            figure.show()

        return fig_meta

    except Exception as exc:
        errstr = 'Failed to write plot image files for float {}: {}'.format(
            float_id,
            id_str
            )
        if hasattr(args, 'halt') and args.halt:
            raise Exception(errstr)
        logger.error('{} ({}: {})'.format(errstr, type(exc).__name__, exc))
        return None

image_server = dict(running = False, restarts = 0)

def StartImageServer():
    """Start Kaleido's sync server: one Chromium browser with --image-tabs tabs for all exports.

    Keeps the browser running for all image exports instead of Kaleido starting one per image
    (about 0.6 s instead of 2.2 s per image). Logs a warning and leaves Kaleido starting a browser
    per image if it can't be started.
    """
    try:
        import kaleido
        kaleido.start_sync_server(n = max(1, args.image_tabs), silence_warnings = True)
        image_server['running'] = True
    except Exception as e:
        logger.warning('Failed to start kaleido server, starting a browser per image: {}'.format(e))

def StopImageServer():
    """Stop Kaleido's sync server if StartImageServer started it."""
    if image_server['running']:
        import kaleido
        kaleido.stop_sync_server(silence_warnings = True)
        image_server['running'] = False

def KillChildBrowsers():
    """Kill the Chrome processes this process started (Linux, from /proc); return how many.

    Only descendants of this process are touched, so the browsers of the other floats the plot
    service runs at the same time are left alone.
    """
    if not os.path.isdir('/proc'):
        return 0
    parent = {}
    for pid in os.listdir('/proc'):
        if not pid.isdigit():
            continue
        try:
            with open('/proc/{}/stat'.format(pid)) as f:
                stat = f.read()
            # the command name is in parentheses and may contain spaces
            parent[int(pid)] = int(stat[stat.rindex(')') + 2:].split()[1])
        except (OSError, ValueError, IndexError):
            continue
    me = os.getpid()
    descendants, frontier = [], [me]
    while frontier:
        p = frontier.pop()
        children = [ c for c, pp in parent.items() if pp == p ]
        descendants += children
        frontier += children
    killed = 0
    for pid in descendants:
        try:
            with open('/proc/{}/comm'.format(pid)) as f:
                name = f.read().strip().lower()
            if 'chrom' in name or 'headless' in name:
                os.kill(pid, 9)
                killed += 1
        except (OSError, ValueError):
            continue
    return killed

def RestartImageServer():
    """Abandon a hung Kaleido server, kill its Chrome and start a new one.

    The hung server's thread can't be joined (stop_sync_server would wait on it forever), so it is
    left behind as a daemon thread: it is marked stopped, so its exit handler does nothing, and a
    new GlobalKaleidoServer replaces kaleido's module-level one, so the old thread and the new
    server share no queues.

    The swap uses Kaleido's private names (checked with kaleido 1.5.0). If they are gone, the hung
    server can't be replaced: its Chrome is killed and image export gives up for this process (no
    restarts left), so the remaining images fail at once instead of each waiting out the watchdog.
    """
    image_server['restarts'] += 1
    try:
        import kaleido
        from kaleido import _sync_server
        old = kaleido._global_server
        old._initialized = False
        _sync_server.GlobalKaleidoServer._instance = None
        kaleido._global_server = _sync_server.GlobalKaleidoServer()
    except Exception as e:
        image_server['restarts'] = IMAGE_EXPORT_MAX_RESTARTS
        n = KillChildBrowsers()
        logger.error('Image export hung; killed {} Chrome process{}, but cannot restart the image browser '
                     '(kaleido internals changed?): {}; no more images are written'.format(
                         n, '' if n == 1 else 'es', e))
        return
    image_server['running'] = False
    n = KillChildBrowsers()
    logger.warning('Image export hung; killed {} Chrome process{}, restarting the image browser ({} of {})'.format(
        n, '' if n == 1 else 'es', image_server['restarts'], IMAGE_EXPORT_MAX_RESTARTS))
    StartImageServer()

class ImageExportTimeout(Exception):
    pass

def CallImageExport(fn, n_images):
    """Call fn() (a plotly.io image export) under the --image-timeout watchdog.

    Runs fn in a daemon thread and waits for it up to args.image_timeout plus
    IMAGE_EXPORT_TIMEOUT_PER_IMAGE_S an image. On a timeout it restarts the image browser
    (RestartImageServer), which makes the stuck call fail or leaves it waiting in its abandoned
    thread, and raises ImageExportTimeout; after IMAGE_EXPORT_MAX_RESTARTS restarts it raises
    without restarting. Exceptions of fn are raised. A timeout of 0 or less calls fn directly.
    """
    timeout = getattr(args, 'image_timeout', IMAGE_EXPORT_TIMEOUT_S)
    if timeout is None or timeout <= 0:
        return fn()
    if image_server['restarts'] >= IMAGE_EXPORT_MAX_RESTARTS:
        raise ImageExportTimeout('image browser restarted {} times already'.format(image_server['restarts']))
    result = {}

    def Run():
        try:
            result['value'] = fn()
        except BaseException as e:
            result['error'] = e

    t = threading.Thread(target = Run, daemon = True)
    limit = timeout + IMAGE_EXPORT_TIMEOUT_PER_IMAGE_S * n_images
    t.start()
    t.join(limit)
    if t.is_alive():
        if image_server['running'] and image_server['restarts'] < IMAGE_EXPORT_MAX_RESTARTS:
            RestartImageServer()
        else:
            # a browser per image (no server) or no restarts left: kill the stuck browser only
            KillChildBrowsers()
        raise ImageExportTimeout('no result after {:.0f} s for {} image{}'.format(
            limit, n_images, '' if n_images == 1 else 's'))
    if 'error' in result:
        raise result['error']
    return result.get('value')

def FlushImageQueue():
    """Write the PNG images queued by WritePlotImageFiles; return the ids of the figures that failed.

    All queued images (a small and a full-size PNG per figure) are rendered in one
    plotly.io.write_images call, which Kaleido spreads over the tabs of its browser
    (--image-tabs, started with the sync server in the main program). Kaleido does not report a
    figure that fails within the batch, so each image whose file is missing or older than the
    batch afterwards is retried alone, which logs the render error; one bad figure doesn't lose
    the others. Then, per figure, the
    thumbnail is made from the small image, the file sizes are recorded in its metadata and the
    --strip-path regex is applied to its paths, as WritePlotImageFiles did before it queued the
    images. A figure whose images could not be written is marked fig_meta['failed'] = True
    (logged, or raised with --halt-on-error, -H); WritePlotFiles drops it from the float page.
    """
    global image_queue
    jobs, image_queue = image_queue, []
    if not jobs:
        return []

    figures, paths, widths, heights = [], [], [], []
    for job in jobs:
        o, m = opts[job['size']], job['fig_meta']
        for path, w, h in ((m['fpath_img_small'], o['small_width'], o['small_height']),
                           (m['fpath_img'], o['width'], o['height'])):
            fig = dict(job['figure'], layout = dict(job['figure'].get('layout', {}), width = w, height = h))
            figures.append(fig)
            paths.append(path)
            widths.append(w)
            heights.append(h)

    # Kaleido 1.x does not raise when some figures of a batch fail to render; it just doesn't write
    # them. So an image counts as written only if its file exists and is newer than the start of
    # the batch, and every other image is retried alone, which raises the render error.
    t_start = time.time() - 1

    def IsWritten(path):
        return os.path.isfile(path) and os.path.getmtime(path) >= t_start

    batch_error = None
    try:
        CallImageExport(lambda: pio.write_images(figures, paths, width = widths, height = heights), len(paths))
    except Exception as e:
        batch_error = e
    retry = [ i for i, path in enumerate(paths) if not IsWritten(path) ]
    if retry:
        logger.warning('{} of {} images not written in one batch{}; writing them one at a time'.format(
            len(retry), len(paths), ': {}'.format(batch_error) if batch_error is not None else ''))
    errors = {}
    for i in retry:
        try:
            CallImageExport(lambda: pio.write_image(figures[i], paths[i], width = widths[i], height = heights[i]), 1)
        except Exception as e:
            errors[i] = e
        if not IsWritten(paths[i]) and i not in errors:
            errors[i] = 'no file written'

    failed = []
    for k, job in enumerate(jobs):
        fig_meta = job['fig_meta']
        try:
            for i in (2 * k, 2 * k + 1):
                if i in errors:
                    raise Exception('Failed to write file: {}: {}'.format(paths[i], errors[i]))
            with Image.open(fig_meta['fpath_img_small']) as image:
                image.thumbnail((opts['figThumb']['width'], opts['figThumb']['height']), resample=Image.BICUBIC)
                image.save(fig_meta['fpath_img_thumb'])
            fig_meta['size_html']       = os.path.getsize(fig_meta['fpath_html'])
            fig_meta['size_img']        = os.path.getsize(fig_meta['fpath_img'])
            fig_meta['size_img_small']  = os.path.getsize(fig_meta['fpath_img_small'])
            fig_meta['size_img_thumb']  = os.path.getsize(fig_meta['fpath_img_thumb'])
            if hasattr(args, 'strip') and len(args.strip):
                for key in ('fpath_html', 'fpath_img', 'fpath_img_small', 'fpath_svg', 'fpath_svg_small', 'fpath_img_thumb'):
                    fig_meta[key] = re.sub(args.strip, '', fig_meta[key])
        except Exception as e:
            fig_meta['failed'] = True
            failed.append(fig_meta['id_str'])
            errstr = 'Failed to write plot image files: {} ({})'.format(fig_meta['fpath'], e)
            if hasattr(args, 'halt') and args.halt:
                raise Exception(errstr)
            logger.error(errstr)
    return failed


"""
Generate CLI arguments:
"""

parser = argparse.ArgumentParser(
    description='Generate aggregate JSON and plot files from JSON listing file(s).')

"""
Generate arguments - logging:
"""

parser.add_argument(
    '-d', '--debug',
    action='store_true',
    dest='debug',
    help='print debug output')

parser.add_argument(
    '-q', '--quiet',
    action='store_true',
    dest='quiet',
    help='suppress output, except for warnings and errors')

parser.add_argument(
    '-v', '--verbose',
    action='store_true',
    dest='verbose',
    help='print verbose output')

"""
Generate arguments - file updating:
"""

parser.add_argument(
    '-f', '--force',
    action='store_true',
    dest='force',
    help='force overwriting of json files, even if listing files are not newer')

parser.add_argument(
    '-H', '--halt-on-error',
    action='store_true',
    dest='halt',
    help='halt execution on first error, otherwise continue processing')

parser.add_argument(
    '-r', '--recursive',
    action='store_true', 
    dest='recursive',
    help='descend into subdirectories subdirectories')

parser.add_argument(
    '-s', '--skip',
    action='store_true',
    dest='skip',
    help='skip directories with existing json files, even if listing files are newer')

"""
Generate arguments - directories:
"""

parser.add_argument(
    '-b', '--bathymetry', '--etopo', '--etopo2',
    default=BATHYMETRY_FILE,
    dest='bathymetry',
    help='read bathymetry for trajectory plots from classic netCDF ETOPO file FILE (default=\'{}\')'.format(BATHYMETRY_FILE),
    metavar='FILE')

parser.add_argument(
    '--image-tabs',
    default=IMAGE_EXPORT_TABS,
    dest='image_tabs',
    type=int,
    help='render PNG images in N browser tabs at once (default={:d})'.format(IMAGE_EXPORT_TABS),
    metavar='N')
parser.add_argument(
    '--image-timeout',
    default=IMAGE_EXPORT_TIMEOUT_S,
    dest='image_timeout',
    type=float,
    help=('restart the image browser when a PNG export call takes longer than S seconds plus {:d} s '
          'an image (default={:d}; 0 disables the watchdog)').format(
        IMAGE_EXPORT_TIMEOUT_PER_IMAGE_S, IMAGE_EXPORT_TIMEOUT_S),
    metavar='S')
parser.add_argument(
    '--meta',
    default=META_DIR,
    dest='meta_dir',
    help=('read the float launch times from the metadata files in DIRECTORY, to recognize startup '
          'messages from resets in the field (default={}; none if it does not exist)').format(META_DIR),
    metavar='DIRECTORY')

parser.add_argument(
    '-D', '--display-figures',
    action='store_true',
    dest='display',
    help='display figures as they are generated')

parser.add_argument(
    '-i', '--include',
    action='append',
    dest='include',
    help='include paths that match regular expression REGEX (e.g. "/alamo/data/json/[0-9]+/jso.*\\.txt")',
    metavar='REGEX')

parser.add_argument(
    '-o', '--output',
    default='.',
    dest='output',
    help='write json files to specified directory (default=\'.\')',
    metavar='DIRECTORY')

parser.add_argument(
    '-p', '--plots',
    dest='plot_output',
    help='write plot files to specified directory',
    metavar='DIRECTORY')

parser.add_argument(
    '-S', '--strip-path',
    default='.*/alamo/',
    dest='strip',
    help='strip string from path(s) written to JSON file (default=\'.*/alamo/\')',
    metavar='REGEX')

parser.add_argument(
    '-x', '--exclude',
    action='append',
    dest='exclude',
    help='exclude paths that match regular expression REGEX',
    metavar='REGEX')

parser.add_argument(
    # action='append',
    nargs='+',
    dest='path_in',
    help='specify one or more paths to directories and/or JSON listing files',
    metavar='PATH ...')

  
"""
Parse arguments:
"""



args = parser.parse_args()


# setup logger

logging.basicConfig(format='%(asctime)s %(levelname)7s %(message)s', datefmt="%Y%m%dT%H%M%S")
logger = logging.getLogger('aggregate-json')
logger.propagate = False

# logger.handlers.clear()

# logger.setLevel(logging.DEBUG)

if not logger.hasHandlers():
    ch = logging.StreamHandler()
    formatter = logging.Formatter('%(asctime)s %(levelname)7s %(message)s', datefmt="%Y%m%dT%H%M%S")
    ch.setFormatter(formatter)
    logger.addHandler(ch)

# Float launch times from the metadata (FieldResetDives, summary deployment)
launch_times = ReadLaunchTimes(args.meta_dir)

# Check logging args:

if hasattr(args, 'debug')   and args.debug:
    logger.setLevel(logging.DEBUG)
elif hasattr(args, 'verbose') and args.verbose:
    logger.setLevel(logging.INFO)
elif hasattr(args, 'quiet')   and args.quiet:
    logger.setLevel(logging.ERROR)
else:
    logger.setLevel(logging.WARNING)


logger.debug('Debug output enabled.')


"""
Start of execution:
"""

try: 
    
    # Check inputs:
    if not hasattr(args, 'output') or not len(args.output):
        args.output = '.'
    elif not os.path.isdir(args.output):
        logger.error('Output directory not found: ' + args.output)

    # Iterate over directories:
    for path in args.path_in:
        if os.path.isdir(path):
            ProcessDirectory(path)
        elif os.path.isfile(path):
            ProcessJsonListingFile(path)
        else:
            logger.error("Invalid path: " + path)
    
    # Aggregate dive data
    
    AggregateDiveData()
    
    del float_map
    gc.collect()
    
    # Write files
    
    WriteAggregateJsonFiles()
    
    if hasattr(args, 'plot_output') and args.plot_output is not None and len(args.plot_output):
        if not os.path.isdir(args.plot_output):
            logger.error('Invalid plot output directory: ' + args.plot_output)
        else:
            # One Chromium browser with --image-tabs tabs renders all PNG images
            if float_aggregate_map:
                StartImageServer()
            try:
                WritePlotFiles()
            finally:
                StopImageServer()

    # Record processed files only after all output has been written

    WriteLastProcessedFiles()

except:
    
    logger.error('Processing failed.')
    raise
