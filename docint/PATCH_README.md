# Patch v2 - how to apply
Unzip into your project root (the folder that contains `backend/`, `frontend/`, `docs/`). Files with the same path overwrite the old ones; new files are added. Then:
    cd backend && python -m pytest -q          # expect 64 passed
No new dependencies. Delete the database file only if you want to re-process old uploads with the new logic.
