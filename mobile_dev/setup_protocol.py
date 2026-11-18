"""Public setup contract shared by the coordinator and installer."""

VERSION = 1


def check(client):
    response = client.get("/bootstrap/capabilities")
    if response.status_code != 200:
        raise RuntimeError(
            "Coordinator setup API unavailable; deploy the coordinator before installing this bundle"
        )
    try:
        supported = response.json().get("setup_api")
    except (ValueError, AttributeError):
        supported = None
    if type(supported) is not int or supported != VERSION:
        raise RuntimeError("Bundle and coordinator setup APIs do not match; use matching releases")
