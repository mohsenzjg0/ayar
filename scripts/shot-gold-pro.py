#!/usr/bin/env python3
"""Capture and verify the full-screen Pro showroom in disposable Chromium.

Usage: python3 scripts/shot-gold-pro.py [output_directory]
The focused browser suite captures desktop, laptop, mobile, feature details
and the showroom opened from light mode. The orbital artwork intentionally
contains fine paths; the previous halo-only pixel probe no longer describes
this design. Inspect the generated screenshots alongside its geometry checks.
"""
import pathlib
import runpy
import sys

if __name__ == '__main__':
    if len(sys.argv) == 1:
        sys.argv.append('/tmp/ayar-pro-review')
    runpy.run_path(str(pathlib.Path(__file__).with_name('test-gold-pro-plans.py')),
                   run_name='__main__')
