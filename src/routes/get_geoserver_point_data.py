from fastapi import APIRouter, Query, HTTPException
from typing import List, Dict, Any, Optional
from datetime import date, timedelta
import requests
import numpy as np
import logging
from rasterio.io import MemoryFile
from concurrent.futures import ThreadPoolExecutor, as_completed

from schemas.geoserver import Coordinate, PointDataRequest, PointDataResult, PointDataResponse

from services.geoserver import (
    generate_date_list,
    generate_climatology_month_list,
    get_geoserver_auth,
    get_geoserver_url,
    get_geoserver_session,
    download_raster,
    MAX_WORKERS,
)

router = APIRouter(tags=["Geoserver"], prefix="/geoserver")

# ---------- Logger ----------
logger = logging.getLogger(__name__)


def process_date_data(date_info: Dict, coordinates: List[List[float]],
                      workspace: str, store: str) -> Optional[List[PointDataResult]]:
    """
    Process data for a specific date and return results for all coordinates.
    Uses the shared GeoServer session for connection pooling.

    - date_info: Dict with "date", "date_str" and "time_subset" of the date to process.
    - coordinates: List of coordinates [[lon, lat], ...].
    - workspace: Geoserver workspace.
    - store: Geoserver store/mosaic.

    Returns the list of values found (empty when no coordinate has a valid value),
    or None when GeoServer did not return a raster for the date.
    """
    results = []
    current_date, date_str, time_subset = date_info['date'], date_info['date_str'], date_info['time_subset']

    # Use shared session for download
    session = get_geoserver_session()
    _, raster_bytes = download_raster(workspace, store, time_subset, session)

    # GeoServer has no raster for this date (or the download failed)
    if raster_bytes is None:
        logger.warning("No data available for date %s", date_str)
        return None

    try:
        # Process the raster and extract values for each coordinate
        with MemoryFile(raster_bytes) as memfile:
            with memfile.open() as raster:
                data_array = raster.read(1)

                for coord in coordinates:
                    lon, lat = coord[0], coord[1]

                    try:
                        # Check if coordinate is within bounds
                        if not (raster.bounds.left <= lon <= raster.bounds.right and
                                raster.bounds.bottom <= lat <= raster.bounds.top):
                            continue

                        # Get value from specific point
                        row, col = raster.index(lon, lat)

                        # Check if indices are within raster dimensions
                        if row < 0 or row >= raster.height or col < 0 or col >= raster.width:
                            continue

                        value = data_array[row, col]

                        # If the exact pixel is NaN, try nearby pixels
                        if np.isnan(value):
                            # Check 3x3 neighborhood
                            found_valid = False
                            for dr in [-1, 0, 1]:
                                for dc in [-1, 0, 1]:
                                    nr, nc = row + dr, col + dc
                                    if (0 <= nr < raster.height and 0 <= nc < raster.width):
                                        nearby_value = data_array[nr, nc]
                                        if not np.isnan(nearby_value) and nearby_value != -9999:
                                            value = nearby_value
                                            found_valid = True
                                            break
                                if found_valid:
                                    break

                        # Filter invalid values
                        if not np.isnan(value) and value != -9999 and (raster.nodata is None or value != raster.nodata):
                            results.append(PointDataResult(
                                coordinate=[lon, lat],
                                date=date_str,
                                value=float(value),
                            ))

                    except Exception:
                        continue

    except Exception as e:
        logger.error("Error processing raster for %s: %s", date_str, e)

    return results


@router.post(
    "/point-data",
    response_model=PointDataResponse,
    responses={
        404: {
            "description": "GeoServer has no raster for the workspace, store and range requested",
            "content": {
                "application/json": {
                    "example": {
                        "detail": "No raster found in GeoServer for workspace 'aclimate', store 'precipitation' "
                                  "and temporality 'daily' between 2024-01-01 and 2024-01-31"
                    }
                }
            }
        }
    },
)
def get_point_data_from_coordinates(
    request: PointDataRequest
):
    """
    Gets point data from a raster for multiple coordinates within a date range.
    
    - **coordinates**: List of coordinates [[lon, lat], [lon, lat]]
    - **start_date**: Start date of the range (YYYY-MM-DD). For "climatology", start month in MM format (01-12)
    - **end_date**: End date of the range (YYYY-MM-DD). For "climatology", end month in MM format (01-12)
    - **workspace**: Geoserver workspace
    - **store**: Geoserver store/mosaic
    - **temporality**: Time frequency - "daily", "monthly", "annual", "climatology" (default: "daily")
    """
    try:
        # Validate credentials are configured
        get_geoserver_auth()

        # Generate date list using shared service
        dates_to_process = []
        start_date = request.start_date
        end_date = request.end_date if request.end_date else request.start_date

        if request.temporality == "climatology":
            # Climatology has one raster per month: start_date and end_date are months in MM format
            base_dates = generate_climatology_month_list(int(start_date), int(end_date))
        else:
            # Use the shared generate_date_list for consistency, then add 'date' field
            base_dates = generate_date_list(start_date, end_date, request.temporality)
        current_date = start_date
        for entry in base_dates:
            dates_to_process.append({
                'date': current_date,
                'date_str': entry['date_str'],
                'time_subset': entry['time_subset'],
            })
            # Advance the current_date for the 'date' field tracking
            if request.temporality == "daily":
                current_date += timedelta(days=1)
            elif request.temporality == "monthly":
                if current_date.month == 12:
                    current_date = current_date.replace(year=current_date.year + 1, month=1)
                else:
                    current_date = current_date.replace(month=current_date.month + 1)
            elif request.temporality == "annual":
                current_date = current_date.replace(year=current_date.year + 1)
            # For climatology, we can keep the current_date as is since it's a single representative date
            # (each result is identified by its month in 'date_str', in MM format)

        # Process dates in parallel
        all_results = []
        # Number of dates for which GeoServer returned a raster
        rasters_found = 0
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
            # Submit all tasks
            future_to_date = {
                executor.submit(
                    process_date_data,
                    date_info,
                    request.coordinates,
                    request.workspace,
                    request.store,
                ): date_info for date_info in dates_to_process
            }

            # Collect results as they complete
            for future in as_completed(future_to_date):
                try:
                    results = future.result()
                except Exception as exc:
                    logger.error("Error processing date: %s", exc)
                    continue
                # None means GeoServer had no raster for that date
                if results is None:
                    continue
                rasters_found += 1
                all_results.extend(results)

        # GeoServer did not return any raster of the range: the workspace, the store or the
        # dates are wrong. An empty list is only returned when rasters exist but the
        # coordinates have no valid value in them.
        if rasters_found == 0:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"No raster found in GeoServer for workspace '{request.workspace}', "
                    f"store '{request.store}' and temporality '{request.temporality}' "
                    f"between {dates_to_process[0]['date_str']} and {dates_to_process[-1]['date_str']}"
                ),
            )

        # Sort results chronologically by date
        all_results.sort(key=lambda x: x.date)

        return {
            "total_results": len(all_results),
            "data": all_results,
        }
    

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error processing point data request: %s", str(e))
        raise HTTPException(status_code=500, detail=f"Error processing data: {str(e)}")