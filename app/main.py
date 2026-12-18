from fastapi import FastAPI

from app.api import router

app = FastAPI(
    title="Distributed Cron Scheduler",
    description=(
        "Cron schedules materialised into leased runs that any number of "
        "workers can claim safely."
    ),
    version="0.1.0",
)
app.include_router(router)
