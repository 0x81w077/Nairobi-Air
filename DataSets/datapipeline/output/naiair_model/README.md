# NaiAir model bundle

Created 2026-11-13 07:52 UTC. Horizon 24 h. Index: US EPA AQI.

## Files
- models/<station_id>.joblib    trained models per station (Ridge, optional gradient boosting, optional alert classifier)
- registry.json                 stations, coordinates, reliability label, method, alert rule, test metrics
- forecasts_latest.json         latest forecast per station
- naiair_features.py            feature builder (identical to training)
- naiair_infer.py               load_registry, load_bundle, prepare_live_frame, forecast, idw_estimate
- aqi_pipeline.py               the project's AQI functions (source of truth)

## Use
    import sys; sys.path.insert(0, "<this folder>")
    import naiair_infer as ni
    reg = ni.load_registry("<this folder>")
    b = ni.load_bundle("<this folder>", "airqo-g5146")
    frame = ni.prepare_live_frame(pm_hourly, weather_hourly)   # at least 8 days of hourly history
    ni.forecast(b, frame)

## Rules
- Reliability label shown to users comes from registry.json; stations labelled "Not better than a guess" use persistence and send no model-based alerts.
- If inputs exceed 1.5 x the training 99.9th percentile the forecast falls back to persistence and "degraded_inputs" lists why.
- Retrain at least monthly; pickles need the same scikit-learn version (see requirements.txt).
