from fastapi import FastAPI
from route import router as route_router
from location import router as location_router

app = FastAPI()

app.include_router(route_router)
app.include_router(location_router)