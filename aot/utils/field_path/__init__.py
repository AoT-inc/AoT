# coding=utf-8
"""Coverage paths for autonomous devices inside a plot.

`planner.plan_coverage()` builds one internal path model (a plain dict);
`adapters` turns it into a file format. Pure geometry: no DB, no Flask, no
device I/O. Nothing here uploads to or starts a vehicle.
"""
