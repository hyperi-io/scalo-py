#  Project:   scalo
#  File:      tests/unit/test_grippo_reexport.py
#  Purpose:   scalo.grippo carries every public grippo name, as the same objects
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""Tests for the ``scalo.grippo`` re-export."""

import importlib.metadata

import grippo
import pytest

import scalo.grippo


def test_all_matches_grippo():
    assert sorted(scalo.grippo.__all__) == sorted(grippo.__all__)


@pytest.mark.parametrize("name", sorted(grippo.__all__))
def test_each_name_is_grippos_own_object(name):
    assert getattr(scalo.grippo, name) is getattr(grippo, name)


@pytest.mark.parametrize("name", ["MASK_VALUE", "mask_url_userinfo", "url_passwords"])
def test_names_consumers_import_are_present(name):
    assert name in scalo.grippo.__all__


def test_installed_grippo_meets_the_floor():
    major, minor, patch = (int(part) for part in importlib.metadata.version("grippo").split(".")[:3])
    assert (major, minor, patch) >= (0, 4, 0)
    assert scalo.grippo.mask_url_userinfo("https://u:p@host/x") != "https://u:p@host/x"
