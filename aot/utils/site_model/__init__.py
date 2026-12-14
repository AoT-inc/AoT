# coding=utf-8
"""
Server-side build of a 3D site model from photos (map layer ``gis_model_3d``).

    engine.py      photos -> GLB (COLMAP + OpenMVS), run as its own process
    capability.py  is the optional engine installed, is there enough memory
    sources.py     uploaded photos of a layer
    jobs.py        job state, one build at a time, start / cancel
    runner.py      detached process that carries one build to the end
    remote.py      hands the build to another AoT server
    align.py       two-point placement

Nothing here runs in the daemon: the daemon drives physical control.

@phase active
@stability experimental
"""
