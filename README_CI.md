# NaiAir automated refresh

Copy `ci/` and `.github/` into the root of the pipeline repo (`~/Desktop/naiair-pipeline`).

## One-time
1. Install the aws CLI locally (any machine that has your DataSets).
2. In fish, set the R2 values (they stay out of history):
   `read -x R2_ACCOUNT_ID; read -s -x R2_ACCESS_KEY_ID; read -s -x R2_SECRET_ACCESS_KEY`
3. From `~/Desktop/Nairobi-Air/Nairobi-Air` (the folder with DataSets/):
   `bash ~/Desktop/naiair-pipeline/ci/state_init.sh`
4. GitHub repo -> Settings -> Secrets and variables -> Actions: add
   `AIRQO_TOKEN`, `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`.
5. Actions -> Refresh data -> Run workflow. Compare the result with your local forecast.
6. When it matches, uncomment the `schedule:` lines in `refresh.yml`.

If validation fails nothing is uploaded and the site keeps the last good data.
