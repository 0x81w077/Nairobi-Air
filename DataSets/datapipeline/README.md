# Nairobi PM data and AQI pipeline

`aqi_pipeline.py` reads the AirQo CSV exports in `calibrated/pm_2.5/`,
`calibrated/pm_10/`, `raw_2.5pm/`, and `raw_10pm/`. It standardizes the PM field
names, parses timestamps as UTC, removes invalid concentrations and duplicate
site/device/parameter/time rows, prefers a calibrated observation when an
export overlaps, and uses raw observations to fill missing calibrated rows.
It resamples each site/device to hourly PM2.5 and PM10, computes rolling
24-hour means and pollutant sub-indices, then uses the higher available
sub-index as AQI. At least 18 valid hourly measurements are required in the
trailing 24-hour window for a pollutant index to be present.

## AQI calculation

The project uses the **US EPA AQI** as a clearly named research scale, because
the local downloads do not include an AQI field. It is not presented as a
Kenya-specific legally prescribed index. For concentration `C`, breakpoint
interval `[C_low, C_high]`, and corresponding AQI interval `[I_low, I_high]`:

```text
I = round((I_high - I_low) / (C_high - C_low) * (C - C_low) + I_low)
```

PM2.5 is truncated to 0.1 µg/m³ and PM10 to integer µg/m³ before interpolation.
The PM2.5 breakpoints use the 2024 EPA AQI revision. PM10 uses the EPA
breakpoints. AQI is calculated from 24-hour means, not individual hourly
readings. The maximum PM2.5/PM10 sub-index is the combined AQI. Values above
the published upper breakpoint are capped at 500.

## Run the pipeline

From the repository root, install dependencies and run:

```bash
python -m pip install -r datapipeline/requirements.txt
python datapipeline/run_pipeline.py
```

Output defaults to `datapipeline/output/nairobi_hourly_aqi.csv`; override it
with `--output PATH`. Use `--root PATH` if the input folders are elsewhere.

## Download historical weather

The calibrated AirQo exports include temperature and humidity readings. For
consistent gridded weather features (including rain, wind, pressure and cloud
cover), download Open-Meteo historical hourly data for stations with valid
Nairobi coordinates:

```bash
python datapipeline/download_weather.py
```

The script derives the date range and station coordinates from
`calibrated/pm_2.5/` and `calibrated/pm_10/`, then saves
`datapipeline/weather/openmeteo_nairobi_hourly.csv`. Join the output to the
hourly AQI data using `site_name`, `device_name` and the UTC `timestamp`.
Requests are split into 180-day chunks. Rerunning skips chunks already
downloaded, so it can resume after an API timeout. Use `--chunk-days` to adjust
chunk size, or `--start-date`, `--end-date`, `--root` or `--output` to override
defaults.

Clean and validate the downloaded file with:

```bash
python datapipeline/clean_weather.py
```

This writes `datapipeline/weather/openmeteo_nairobi_hourly_clean.csv`, sorts by
station and UTC hour, removes invalid keys and duplicate station/hour rows,
and marks out-of-range weather values as missing. It reports missing hourly
coverage without interpolating it. The current download passed these checks
with 81 stations and no missing hours or duplicate rows.

## Clean and combine calibrated PM exports

The calibrated files share a schema, but include overlapping rows, missing
calibrated values, some negative PM10 readings, and placeholder or out-of-area
coordinates. Combine and clean them into one file per pollutant with:

```bash
python datapipeline/clean_calibrated.py
```

Outputs are written to `calibrated/clean/pm2_5_calibrated_clean.csv` and
`calibrated/clean/pm10_calibrated_clean.csv`. The script drops rows without a
valid timestamp, site name, or nonnegative calibrated concentration; removes
duplicate site/device/timestamp rows with a deterministic metadata preference;
and sets coordinates outside metropolitan Nairobi to missing while retaining
the PM reading. Raw, uncalibrated values are preserved in their own columns,
but are not used to fill missing calibrated values. Use `--root` or
`--output-dir` to change paths.

## Forecasting notebook

Open `aqi_forecasting.ipynb` from the repository root. It compares Random
Forest and XGBoost using lag/calendar features, and GRU/LSTM networks using
24-hour sequences. The holdout is the latest 20% of the selected station's
history, and the target is AQI 24 hours after the feature timestamp. Install
`xgboost` and `tensorflow` to include those model runs. This is a baseline;
review station coverage and use a time-series validation strategy for model
selection before relying on forecasts.
