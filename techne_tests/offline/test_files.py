"""mesh_of_file's pure parts (0.24.0): moving points by a component's transform, writing the STL."""
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(__file__))
import test_research  # noqa: E402,F401  - installs the Windows stand-ins

from solidworks_mcp.ext_files import place, write_stl  # noqa: E402


def test_place_reads_the_rotation_a_column_at_a_time():
    # a quarter turn about Z (columns: x -> y, y -> -x), then 10 mm along x
    xf = [0, 1, 0, -1, 0, 0, 0, 0, 1, 0.010, 0, 0, 1, 0, 0, 0]
    out = place([0.001, 0, 0, 0, 0.002, 0.003], xf)
    assert [round(v, 6) for v in out] == [0.010, 0.001, 0.0, 0.008, 0.0, 0.003]
    assert place([1, 2, 3], None) == [1, 2, 3]
    assert place([1, 2, 3], [0] * 9 + [1, 1, 1] + [0])[:3] == [1, 1, 1]  # a zero scale counts as 1


def test_write_stl_is_binary_with_a_normal_per_triangle(tmp_path):
    path = str(tmp_path / "t.stl")
    n = write_stl(path, [0, 0, 0, 1, 0, 0, 0, 1, 0] * 2 + [5])  # a stray number is ignored
    data = open(path, "rb").read()
    assert n == 2 and len(data) == 84 + 2 * 50 and struct.unpack("<I", data[80:84])[0] == 2
    normal = struct.unpack("<3f", data[84:96])
    assert normal == (0.0, 0.0, 1.0)
    assert not os.path.exists(path + ".tmp")
