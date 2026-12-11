from fastapi import APIRouter, HTTPException, Query
import logging

from schemas.geoserver import LayerStyle, LayerStylesResponse

from services.geoserver import (
    GeoServerLayerNotFoundError,
    GeoServerRequestError,
    get_geoserver_auth,
    get_wms_layer_styles,
)

router = APIRouter(tags=["Geoserver"], prefix="/geoserver")

# ---------- Logger ----------
logger = logging.getLogger(__name__)


@router.get(
    "/styles-layers",
    response_model=LayerStylesResponse,
    responses={
        404: {
            "description": "The workspace or the layer does not exist in GeoServer",
            "content": {
                "application/json": {
                    "example": {
                        "detail": "Layer 'precipitation' not found in workspace 'aclimate'"
                    }
                }
            }
        },
        502: {
            "description": "GeoServer is not available or returned an error",
            "content": {
                "application/json": {
                    "example": {"detail": "GeoServer WMS request failed: ..."}
                }
            }
        }
    }
)
def get_layer_styles(
    workspace: str = Query(..., min_length=1, description="Geoserver workspace (e.g. 'climate_historical_monthly')"),
    store: str = Query(..., min_length=1, description="Geoserver store/mosaic (e.g. 'climate_historical_monthly_ni_prec')"),
):
    """
    Gets the styles that a GeoServer layer has, with their color maps.

    It uses the same workspace and store as `/geoserver/point-data` and
    `/geoserver/polygon-data`. The default style of the layer is returned first and
    marked with `is_default`. `color_map` has the breaks (color, value, label and
    opacity) needed to draw a legend; it is empty for styles without a color map.

    - **workspace**: Geoserver workspace
    - **store**: Geoserver store/mosaic
    """
    try:
        # Validate credentials are configured
        get_geoserver_auth()

        raw_styles = get_wms_layer_styles(workspace, store)

        styles = []
        # Convert every style read from GeoServer to the response schema
        for raw_style in raw_styles:
            # Styles without name cannot be requested later, so they are left out
            if not raw_style.get("name"):
                continue
            styles.append(LayerStyle(**raw_style))

        # The default style goes first; the rest keep the order given by GeoServer
        styles.sort(key=lambda style: not style.is_default)

        return LayerStylesResponse(workspace=workspace, store=store, styles=styles)

    except HTTPException:
        raise
    except GeoServerLayerNotFoundError as e:
        logger.warning("Styles requested for a missing layer (%s:%s): %s", workspace, store, e)
        raise HTTPException(
            status_code=404,
            detail=f"Layer '{store}' not found in workspace '{workspace}'",
        )
    except GeoServerRequestError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        logger.error("Error processing layer styles request: %s", str(e))
        raise HTTPException(status_code=500, detail=f"Error processing data: {str(e)}")
