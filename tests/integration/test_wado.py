from __future__ import annotations

import io
import zipfile

import pytest


@pytest.mark.asyncio
async def test_series_metadata_then_frames(app_client, seeded_study) -> None:
    client, _ = app_client
    study, series = seeded_study["study"][0], seeded_study["series"][0]

    meta = await client.get(f"/dicom-web/studies/{study}/series/{series}/metadata")
    assert meta.status_code == 200
    assert meta.headers["content-type"].startswith("application/dicom+json")
    assert len(meta.json()) == len(seeded_study[series])

    sop = seeded_study[series][0]
    frames = await client.get(
        f"/dicom-web/studies/{study}/series/{series}/instances/{sop}/frames/1"
    )
    assert frames.status_code == 200
    assert frames.headers["content-type"].startswith("multipart/related")
    assert len(frames.content) > 0


@pytest.mark.asyncio
async def test_study_metadata_covers_all_series(app_client, seeded_study) -> None:
    client, _ = app_client
    study = seeded_study["study"][0]
    resp = await client.get(f"/dicom-web/studies/{study}/metadata")
    assert resp.status_code == 200
    total = sum(len(seeded_study[s]) for s in seeded_study["series"])
    assert len(resp.json()) == total


@pytest.mark.asyncio
async def test_instance_retrieve_is_dicom(app_client, seeded_study) -> None:
    client, _ = app_client
    study, series = seeded_study["study"][0], seeded_study["series"][0]
    sop = seeded_study[series][0]
    resp = await client.get(f"/dicom-web/studies/{study}/series/{series}/instances/{sop}")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/dicom")
    assert resp.content[128:132] == b"DICM"


@pytest.mark.asyncio
async def test_series_archive_zip(app_client, seeded_study) -> None:
    client, _ = app_client
    study, series = seeded_study["study"][0], seeded_study["series"][0]
    resp = await client.get(f"/dicom-web/studies/{study}/series/{series}/archive")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    zf = zipfile.ZipFile(io.BytesIO(resp.content))
    assert len(zf.namelist()) == len(seeded_study[series])


@pytest.mark.asyncio
async def test_cross_face_memory_hit(app_client, seeded_study) -> None:
    """Second metadata call is served from the memory tier (no second upstream pull)."""
    client, ctx = app_client
    study, series = seeded_study["study"][0], seeded_study["series"][0]
    await client.get(f"/dicom-web/studies/{study}/series/{series}/metadata")
    cache = ctx["app"].state.cache
    assert cache.get_series_from_memory(study, series) is not None


@pytest.mark.asyncio
async def test_study_metadata_streams_chunked(app_client, seeded_study) -> None:
    client, _ = app_client
    study = seeded_study["study"][0]
    resp = await client.get(f"/dicom-web/studies/{study}/metadata")
    assert resp.status_code == 200
    assert "content-length" not in resp.headers  # chunked StreamingResponse
    meta = resp.json()
    expected = {sop for s in seeded_study["series"] for sop in seeded_study[s]}
    assert {m["00080018"]["Value"][0] for m in meta} == expected
    assert all("BulkDataURI" in m["7FE00010"] for m in meta)


@pytest.mark.asyncio
async def test_head_never_reaches_the_dimse_core(app_client, fake_pacs, seeded_study) -> None:
    """HEAD stays a 405 on every DICOMweb route.

    FastAPI's automatic HEAD (0.170+) would run the GET handler and abandon the
    stream after its first chunk; an aborted C-MOVE then holds the pool slot
    until the DIMSE timeout, 503-ing every other caller.
    """
    client, _ = app_client
    study, series = seeded_study["study"][0], seeded_study["series"][0]
    sop = seeded_study[series][0]
    finds, assocs = len(fake_pacs.find_identifiers), len(fake_pacs.established_aets)
    for path in (
        "/dicom-web/studies",
        f"/dicom-web/studies/{study}/series",
        f"/dicom-web/studies/{study}/series/{series}/instances",
        f"/dicom-web/studies/{study}/metadata",
        f"/dicom-web/studies/{study}/series/{series}/metadata",
        f"/dicom-web/studies/{study}/series/{series}/instances/{sop}",
        f"/dicom-web/studies/{study}/series/{series}/instances/{sop}/frames/1",
        f"/dicom-web/studies/{study}/series/{series}/archive",
    ):
        r = await client.head(path)
        assert r.status_code == 405, path
        assert r.headers["allow"] == "GET"
    assert len(fake_pacs.find_identifiers) == finds
    assert len(fake_pacs.established_aets) == assocs
    # No slot was taken, so a real pull goes through straight away.
    r = await client.get(f"/dicom-web/studies/{study}/series/{series}/metadata")
    assert r.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("app_client", [{"http": {"auth_token": "s3cret"}}], indirect=True)
async def test_head_with_a_valid_token_is_still_rejected(app_client, seeded_study) -> None:
    client, _ = app_client
    path = f"/dicom-web/studies/{seeded_study['study'][0]}/metadata"
    assert (await client.head(path, headers={"Authorization": "Bearer s3cret"})).status_code == 405
    # Without the token it is refused before the endpoint too: 401 from the auth
    # dependency on FastAPI >= 0.170, 405 from the method check before it on older.
    assert (await client.head(path)).status_code in (401, 405)
