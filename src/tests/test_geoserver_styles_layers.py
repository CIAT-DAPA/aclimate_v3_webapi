from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
import requests

from conftest import client
from services.geoserver import (
    GeoServerLayerNotFoundError,
    GeoServerRequestError,
    get_wms_layer_styles,
    parse_sld_styles,
)

ROUTE = "routes.get_geoserver_styles_layers"

# GetStyles answer of a raster layer with two styles: an alternative one (listed first)
# and the default one. The second color map has no type and an entry without number.
SLD_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<sld:StyledLayerDescriptor xmlns="http://www.opengis.net/sld" xmlns:sld="http://www.opengis.net/sld"
    xmlns:ogc="http://www.opengis.net/ogc" version="1.0.0">
  <sld:NamedLayer>
    <sld:Name>climate_historical_monthly:climate_historical_monthly_ni_prec</sld:Name>
    <sld:UserStyle>
      <sld:Name>prec_intervals</sld:Name>
      <sld:Title>Precipitation by ranges</sld:Title>
      <sld:FeatureTypeStyle>
        <sld:Rule>
          <sld:RasterSymbolizer>
            <sld:ColorMap type="intervals">
              <sld:ColorMapEntry color="#ffffcc" quantity="50" label="&lt; 50"/>
              <sld:ColorMapEntry color="#253494" quantity="${env('max', 400)}" label="max" opacity="0.5"/>
            </sld:ColorMap>
          </sld:RasterSymbolizer>
        </sld:Rule>
      </sld:FeatureTypeStyle>
    </sld:UserStyle>
    <sld:UserStyle>
      <sld:Name>prec_monthly</sld:Name>
      <sld:Title>Monthly precipitation</sld:Title>
      <sld:IsDefault>1</sld:IsDefault>
      <sld:FeatureTypeStyle>
        <sld:Rule>
          <sld:RasterSymbolizer>
            <sld:Opacity>1.0</sld:Opacity>
            <sld:ColorMap>
              <sld:ColorMapEntry color="#ffffcc" quantity="0" label="0" opacity="0"/>
              <sld:ColorMapEntry color="#41b6c4" quantity="100.5" label="100" opacity="1.0"/>
              <sld:ColorMapEntry color="#253494" quantity="400" label="400" opacity="1.0"/>
            </sld:ColorMap>
          </sld:RasterSymbolizer>
        </sld:Rule>
      </sld:FeatureTypeStyle>
    </sld:UserStyle>
  </sld:NamedLayer>
</sld:StyledLayerDescriptor>"""

# GetStyles answer of a vector layer: a style without color map
SLD_VECTOR_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<StyledLayerDescriptor xmlns="http://www.opengis.net/sld" version="1.0.0">
  <NamedLayer>
    <Name>administrative:colombia_adm1</Name>
    <UserStyle>
      <Name>polygon</Name>
      <IsDefault>true</IsDefault>
      <FeatureTypeStyle>
        <Rule>
          <Name>rule1</Name>
          <Title>Gray polygon</Title>
          <PolygonSymbolizer><Fill><CssParameter name="fill">#AAAAAA</CssParameter></Fill></PolygonSymbolizer>
        </Rule>
      </FeatureTypeStyle>
    </UserStyle>
  </NamedLayer>
</StyledLayerDescriptor>"""

# WMS error returned by GeoServer (with status 200) when the layer does not exist
LAYER_NOT_FOUND_XML = b"""<?xml version="1.0" encoding="UTF-8" standalone="no"?>
<ServiceExceptionReport version="1.1.1">
  <ServiceException code="LayerNotDefined" locator="layers">
      Could not find layer aclimate:missing
  </ServiceException>
</ServiceExceptionReport>"""

# Any other WMS error
OTHER_ERROR_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<ServiceExceptionReport version="1.1.1">
  <ServiceException code="OperationNotSupported">GetStyles is disabled</ServiceException>
</ServiceExceptionReport>"""

EXPECTED_DEFAULT_STYLE = {
    "name": "prec_monthly",
    "title": "Monthly precipitation",
    "is_default": True,
    "color_map_type": "ramp",
    "color_map": [
        {"color": "#ffffcc", "quantity": 0.0, "label": "0", "opacity": 0.0},
        {"color": "#41b6c4", "quantity": 100.5, "label": "100", "opacity": 1.0},
        {"color": "#253494", "quantity": 400.0, "label": "400", "opacity": 1.0},
    ],
}

EXPECTED_INTERVALS_STYLE = {
    "name": "prec_intervals",
    "title": "Precipitation by ranges",
    "is_default": False,
    "color_map_type": "intervals",
    "color_map": [
        {"color": "#ffffcc", "quantity": 50.0, "label": "< 50", "opacity": None},
        # The quantity is an SLD expression, not a number
        {"color": "#253494", "quantity": None, "label": "max", "opacity": 0.5},
    ],
}


class FakeResponse:
    """Minimal requests.Response double."""

    def __init__(self, status_code=200, content=b""):
        self.status_code = status_code
        self.content = content
        self.text = content.decode("utf-8", errors="ignore")

    def raise_for_status(self):
        """Raise an HTTPError for error status codes, like requests does."""
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(f"{self.status_code} Server Error")


class FakeSession:
    """requests.Session double that records the requested URLs and returns queued responses."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.urls = []

    def get(self, url, timeout=None):
        """Record the URL and return the next queued response (or raise it if it is an exception)."""
        self.urls.append(url)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


@pytest.fixture(autouse=True)
def mock_geoserver_auth():
    """Avoid requiring real GeoServer credentials in the tests."""
    with patch(f"{ROUTE}.get_geoserver_auth", return_value=("user", "password")):
        yield


# ---------- Service ----------

def test_parse_sld_styles_reads_names_default_flag_and_color_maps():
    styles = parse_sld_styles(SLD_XML)

    # The styles keep the order of the document
    assert styles == [EXPECTED_INTERVALS_STYLE, EXPECTED_DEFAULT_STYLE]


def test_parse_sld_styles_returns_empty_color_map_for_vector_styles():
    styles = parse_sld_styles(SLD_VECTOR_XML)

    # The style name is its own Name, not the name of one of its rules
    assert styles == [
        {"name": "polygon", "title": None, "is_default": True, "color_map_type": None, "color_map": []}
    ]


def test_parse_sld_styles_raises_layer_not_found():
    with pytest.raises(GeoServerLayerNotFoundError):
        parse_sld_styles(LAYER_NOT_FOUND_XML)


@pytest.mark.parametrize("content", [
    OTHER_ERROR_XML,
    b"this is not xml",
    b"<html><body>Login</body></html>",
])
def test_parse_sld_styles_raises_request_error_for_other_answers(content):
    with pytest.raises(GeoServerRequestError) as exc_info:
        parse_sld_styles(content)

    # These errors are not reported as a missing layer
    assert not isinstance(exc_info.value, GeoServerLayerNotFoundError)


def test_get_wms_layer_styles_requests_get_styles_of_the_layer():
    session = FakeSession([FakeResponse(content=SLD_XML)])

    styles = get_wms_layer_styles("climate_historical_monthly", "climate_historical_monthly_ni_prec", session)

    assert len(styles) == 2
    assert "/climate_historical_monthly/wms?" in session.urls[0]
    query = {key: values[0] for key, values in parse_qs(urlparse(session.urls[0]).query).items()}
    assert query == {
        "service": "WMS",
        "version": "1.1.1",
        "request": "GetStyles",
        "layers": "climate_historical_monthly:climate_historical_monthly_ni_prec",
    }


def test_get_wms_layer_styles_raises_layer_not_found_when_workspace_does_not_exist():
    # GeoServer answers 404 when the workspace of the URL does not exist
    with pytest.raises(GeoServerLayerNotFoundError):
        get_wms_layer_styles("missing_workspace", "layer", FakeSession([FakeResponse(status_code=404)]))


@pytest.mark.parametrize("response", [
    FakeResponse(status_code=500),
    FakeResponse(status_code=401),
    requests.exceptions.ConnectionError("connection refused"),
])
def test_get_wms_layer_styles_raises_request_error_when_geoserver_fails(response):
    with pytest.raises(GeoServerRequestError) as exc_info:
        get_wms_layer_styles("aclimate", "precipitation", FakeSession([response]))

    assert not isinstance(exc_info.value, GeoServerLayerNotFoundError)


# ---------- Endpoint ----------

def _get_styles(**params):
    """Call the endpoint with the default workspace and store, overridden by keyword arguments."""
    query = {"workspace": "climate_historical_monthly", "store": "climate_historical_monthly_ni_prec"}
    query.update(params)
    return client.get("/geoserver/styles-layers", params=query)


def test_styles_layers_returns_styles_with_default_first():
    session = FakeSession([FakeResponse(content=SLD_XML)])
    with patch("services.geoserver.get_geoserver_session", return_value=session):
        response = _get_styles()

    assert response.status_code == 200
    assert response.json() == {
        "workspace": "climate_historical_monthly",
        "store": "climate_historical_monthly_ni_prec",
        # The default style goes first even if GeoServer lists it last
        "styles": [EXPECTED_DEFAULT_STYLE, EXPECTED_INTERVALS_STYLE],
    }


def test_styles_layers_uses_the_workspace_and_store_given():
    with patch(f"{ROUTE}.get_wms_layer_styles", return_value=[]) as mock_styles:
        response = _get_styles(workspace="guatemala_climate", store="precipitation")

    assert response.status_code == 200
    assert response.json() == {"workspace": "guatemala_climate", "store": "precipitation", "styles": []}
    mock_styles.assert_called_once_with("guatemala_climate", "precipitation")


def test_styles_layers_returns_style_without_color_map_for_vector_layers():
    session = FakeSession([FakeResponse(content=SLD_VECTOR_XML)])
    with patch("services.geoserver.get_geoserver_session", return_value=session):
        response = _get_styles(workspace="administrative", store="colombia_adm1")

    assert response.status_code == 200
    assert response.json()["styles"] == [
        {"name": "polygon", "title": None, "is_default": True, "color_map_type": None, "color_map": []}
    ]


def test_styles_layers_skips_styles_without_name():
    raw_styles = [
        {"name": None, "title": None, "is_default": False, "color_map_type": None, "color_map": []},
        {"name": "prec", "title": None, "is_default": True, "color_map_type": None, "color_map": []},
    ]
    with patch(f"{ROUTE}.get_wms_layer_styles", return_value=raw_styles):
        response = _get_styles()

    assert [style["name"] for style in response.json()["styles"]] == ["prec"]


@pytest.mark.parametrize("session_response", [
    # The layer does not exist in the workspace
    FakeResponse(content=LAYER_NOT_FOUND_XML),
    # The workspace does not exist
    FakeResponse(status_code=404),
])
def test_styles_layers_returns_404_when_layer_does_not_exist(session_response):
    session = FakeSession([session_response])
    with patch("services.geoserver.get_geoserver_session", return_value=session):
        response = _get_styles(workspace="aclimate", store="missing")

    assert response.status_code == 404
    assert response.json()["detail"] == "Layer 'missing' not found in workspace 'aclimate'"


@pytest.mark.parametrize("session_response", [
    FakeResponse(status_code=500),
    FakeResponse(content=OTHER_ERROR_XML),
    requests.exceptions.ConnectionError("connection refused"),
])
def test_styles_layers_returns_502_when_geoserver_fails(session_response):
    session = FakeSession([session_response])
    with patch("services.geoserver.get_geoserver_session", return_value=session):
        response = _get_styles()

    assert response.status_code == 502


@pytest.mark.parametrize("params", [
    {"workspace": "aclimate"},
    {"store": "precipitation"},
    {"workspace": "", "store": "precipitation"},
    {"workspace": "aclimate", "store": ""},
])
def test_styles_layers_returns_422_when_parameters_are_missing_or_empty(params):
    with patch(f"{ROUTE}.get_wms_layer_styles", return_value=[]) as mock_styles:
        response = client.get("/geoserver/styles-layers", params=params)

    assert response.status_code == 422
    mock_styles.assert_not_called()
