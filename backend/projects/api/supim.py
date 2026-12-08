import itertools
import json
import logging
import os

import requests
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.views.decorators.http import require_POST

from projects.api.helper import get_commodity, get_project, get_site
from projects.helper.validator import checkProfile
from projects.models import Commodity, SupIm


@login_required
def handleSupIm(request, project_name, site_name, com_name):
    if request.method == "GET":
        return getSupIm(request, project_name, site_name, com_name)
    elif request.method == "DELETE":
        return deleteSupIm(request, project_name, site_name, com_name)
    else:
        return HttpResponse("Method not allowed", status=405)


def getSupIm(request, project_name, site_name, com_name):
    project = get_project(request.user, project_name)
    site = get_site(project, site_name)
    commodity = get_commodity(site, com_name)

    supim = newest_supim(commodity)
    if supim is None:
        return JsonResponse({})
    return JsonResponse({"data": supim.steps})


def deleteSupIm(request, project_name, site_name, com_name):
    project = get_project(request.user, project_name)
    site = get_site(project, site_name)
    commodity = get_commodity(site, com_name)

    SupIm.objects.filter(commodity=commodity).delete()
    return HttpResponse("SupIm deleted", status=200)


api_key = os.getenv("RN_KEY")
logger = logging.getLogger(__name__)


def newest_supim(commodity):
    """Return the commodity's SupIm, or None.

    Projects can hold several SupIms for one commodity from before
    save_supim() existed. Use the newest and log the others, so that the
    project keeps working and the duplicates can be deleted.
    """
    supims = list(SupIm.objects.filter(commodity=commodity).order_by("-id"))
    if len(supims) > 1:
        logger.warning(
            "Site %s, commodity %s has %d SupIm profiles; using the newest",
            commodity.site.name,
            commodity.name,
            len(supims),
        )
    return supims[0] if supims else None


def save_supim(supim):
    """Save a new SupIm unless the commodity already has one.

    Several writers can run for one commodity at the same time: the
    background query after adding a preset or moving a site, a manual
    query and an upload. Locking the commodity row makes them take turns,
    and the first one wins. Returns whether the SupIm was saved.
    """
    with transaction.atomic():
        Commodity.objects.select_for_update().get(pk=supim.commodity_id)
        if SupIm.objects.filter(commodity_id=supim.commodity_id).exists():
            return False
        supim.save()
        return True


# Seconds to wait for Renewables.ninja
RN_TIMEOUT = 60


class SupImQueryError(Exception):
    """A SupIm profile could not be fetched from Renewables.ninja."""


def check_rn_response(response):
    if response.status_code != 200:
        raise SupImQueryError(
            f"Renewables.ninja returned {response.status_code}: {response.text[:200]}"
        )


def check_rn_key():
    if not api_key:
        raise SupImQueryError("No Renewables.ninja API key (RN_KEY) is configured")


def query_logged(query, site, commodity):
    """Run querySolar or queryWind, logging a failure instead of raising.

    For queries started in the background, where nobody sees an error.
    """
    try:
        query(site, commodity)
    except (SupImQueryError, requests.RequestException) as e:
        logger.warning(
            "SupIm query for site %s, commodity %s failed: %s",
            site.name,
            commodity.name,
            e,
        )


@login_required
@require_POST
def uploadSupImProfile(request, project_name, site_name, com_name):
    project = get_project(request.user, project_name)
    site = get_site(project, site_name)
    commodity = get_commodity(site, com_name)

    if SupIm.objects.filter(commodity=commodity).exists():
        return HttpResponse("SupIm already exists for this commodity", status=409)

    profile = json.loads(request.body)
    if not checkProfile(profile):
        return HttpResponse(
            "Profile needs to be an array with exactly 8760 numbers", status=400
        )

    supim = SupIm(
        name="Uploaded profile",
        description="Profile uploaded by user",
        commodity=commodity,
        steps=profile,
    )
    if not save_supim(supim):
        return HttpResponse("SupIm already exists for this commodity", status=409)

    return JsonResponse({"detail": "SupIm uploaded"})


@login_required
@require_POST
def querySupIm(request, project_name, site_name, com_name, type):
    project = get_project(request.user, project_name)
    site = get_site(project, site_name)
    commodity = get_commodity(site, com_name)

    if SupIm.objects.filter(commodity=commodity).exists():
        return HttpResponse("SupIm already exists for this commodity", status=409)

    if type == "Solar":
        query = querySolar
    elif type == "Wind":
        query = queryWind
    else:
        return HttpResponse(
            "This commodity does not provide a default supim", status=404
        )

    try:
        query(site, commodity)
    except (SupImQueryError, requests.RequestException) as e:
        logger.warning("SupIm query failed: %s", e)
        return HttpResponse(f"SupIm query failed: {e}", status=502)

    return JsonResponse({"detail": "SupIm added"})


year = 2022


def querySolar(site, commodity):
    check_rn_key()
    response1 = requests.get(
        "https://www.renewables.ninja/api/data/pv",
        {
            "lat": site.lat,
            "lon": site.lon,
            "date_from": str(year - 1) + "-12-31",
            "date_to": str(year) + "-06-30",
            "local_time": True,
            "dataset": "merra2",
            "system_loss": 0.1,
            "tracking": 0,
            "azim": 180,
            "format": "json",
            "capacity": 1,
            "tilt": 35,
        },
        headers={"Authorization": f"Token {api_key}"},
        timeout=RN_TIMEOUT,
    )
    check_rn_response(response1)
    response2 = requests.get(
        "https://www.renewables.ninja/api/data/pv",
        {
            "lat": site.lat,
            "lon": site.lon,
            "date_from": str(year) + "-07-01",
            "date_to": str(year + 1) + "-01-01",
            "local_time": True,
            "dataset": "merra2",
            "system_loss": 0.1,
            "tracking": 0,
            "azim": 180,
            "format": "json",
            "capacity": 1,
            "tilt": float(abs(site.lat)) * 0.73,
        },
        headers={"Authorization": f"Token {api_key}"},
        timeout=RN_TIMEOUT,
    )
    check_rn_response(response2)

    data = itertools.chain(
        response1.json()["data"].values(), response2.json()["data"].values()
    )
    supim = SupIm(
        name="Solar",
        description="Solar data queried from renewable ninja",
        commodity=commodity,
        steps=[
            entry["electricity"] for entry in data if str(year) in entry["local_time"]
        ],
    )
    # If another query or an upload got there first, keep that one
    save_supim(supim)


def queryWind(site, commodity):
    check_rn_key()
    response1 = requests.get(
        "https://www.renewables.ninja/api/data/wind",
        {
            "lat": site.lat,
            "lon": site.lon,
            "date_from": str(year - 1) + "-12-31",
            "date_to": str(year) + "-06-30",
            "local_time": True,
            "dataset": "merra2",
            "height": 100,
            "capacity": 1,
            "turbine": "Vestas V80 2000",
            "format": "json",
        },
        headers={"Authorization": f"Token {api_key}"},
        timeout=RN_TIMEOUT,
    )
    check_rn_response(response1)
    response2 = requests.get(
        "https://www.renewables.ninja/api/data/wind",
        {
            "lat": site.lat,
            "lon": site.lon,
            "date_from": str(year) + "-07-01",
            "date_to": str(year + 1) + "-01-01",
            "local_time": True,
            "dataset": "merra2",
            "height": 100,
            "capacity": 1,
            "turbine": "Vestas V80 2000",
            "format": "json",
        },
        headers={"Authorization": f"Token {api_key}"},
        timeout=RN_TIMEOUT,
    )
    check_rn_response(response2)

    data = itertools.chain(
        response1.json()["data"].values(), response2.json()["data"].values()
    )
    supim = SupIm(
        name="Wind",
        description="Wind data queried from renewable ninja",
        commodity=commodity,
        steps=[
            entry["electricity"] for entry in data if str(year) in entry["local_time"]
        ],
    )
    # If another query or an upload got there first, keep that one
    save_supim(supim)
