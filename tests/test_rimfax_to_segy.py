import csv
import struct
import tempfile
import unittest
from pathlib import Path

from deltagpr.rimfax_to_segy import convert_cdr


class RimfaxExportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cdr = Path(tmp.name) / "rimfax_calibrated_00725.csv"
        self.output = Path(tmp.name) / "segy"

    def write_cdr(self, rows):
        with self.cdr.open("w", newline="", encoding="utf-8") as file:
            writer = csv.writer(file)
            writer.writerow(
                [
                    "record_type",
                    "config_id",
                    "sol",
                    "sounding_number_sol",
                    "sample_time_increment",
                    "n_samples_time",
                    "ant_lon",
                    "ant_lat",
                    "ant_elev",
                    "utc",
                    "s0001",
                    "s0002",
                ]
            )
            writer.writerows(rows)

    def test_splits_active_soundings_by_mode_and_sampling_layout(self):
        self.write_cdr(
            [
                (
                    0,
                    26,
                    725,
                    1,
                    "0.0088646",
                    2,
                    77,
                    18,
                    -2122.492,
                    "2023-03-05T14:57:43.150",
                    -1.5,
                    2.5,
                ),
                (0, 78, 725, 2, "0.0177293", 2, "", "", "", "", 3.5, -4.5),
                (0, 214, 725, 3, "0.0709461", 2, "", "", "", "", 4.5, -5.5),
                (1, 26, 725, 4, "", "", "", "", "", "", "", ""),
                (0, 26, 725, 5, "0.0088646", 1, "", "", "", "", 6.5, ""),
                (0, 26, 725, 6, "0.00886460", 2, "", "", "", "", -7.5, 8.5),
                (0, 240, 725, 7, "", "", "", "", "", "", "", ""),
            ]
        )
        files = {
            path.stem: path.read_bytes() for path in convert_cdr(self.cdr, self.output)
        }
        self.assertEqual(
            set(files),
            {
                "rimfax_00725_shallow_2samp_0.0088646ns",
                "rimfax_00725_shallow_1samp_0.0088646ns",
                "rimfax_00725_surface_2samp_0.0177293ns",
                "rimfax_00725_deep_2samp_0.0709461ns",
            },
        )
        data = files["rimfax_00725_shallow_2samp_0.0088646ns"]
        self.assertEqual(len(data), 3600 + 2 * (240 + 8))
        self.assertEqual(struct.unpack_from(">HH", data, 3216), (0, 0))
        self.assertAlmostEqual(
            struct.unpack_from(">d", data, 3272)[0] * 1000, 0.0088646
        )
        self.assertEqual(struct.unpack_from(">q", data, 3512), (2,))
        self.assertEqual(struct.unpack_from(">4i", data, 3600), (1, 1, 725, 1))
        self.assertEqual(struct.unpack_from(">4i", data, 3848), (2, 2, 725, 6))
        self.assertEqual(
            struct.unpack_from(">h4ih", data, 3670),
            (-1000, 277200000, 64800000, 277200000, 64800000, 2),
        )
        self.assertEqual(struct.unpack_from(">ii", data, 3640), (-2122492, -2122492))
        self.assertEqual(
            struct.unpack_from(">6h", data, 3756), (2023, 64, 14, 57, 43, 4)
        )
        self.assertEqual(data[3848 + 68 : 3848 + 90], bytes(22))
        self.assertEqual(struct.unpack_from(">2f", data, 3840), (-1.5, 2.5))
        self.assertEqual(struct.unpack_from(">2f", data, 4088), (-7.5, 8.5))
        short = files["rimfax_00725_shallow_1samp_0.0088646ns"]
        self.assertEqual(len(short), 3600 + 240 + 4)
        self.assertEqual(struct.unpack_from(">f", short, 3840), (6.5,))

    def test_exports_only_selected_modes(self):
        self.write_cdr(
            [
                (0, 26, 725, 1, "0.0088646", 2, "", "", "", "", 1.5, 2.5),
                (0, 214, 725, 2, "0.0709461", 2, "", "", "", "", 3.5, 4.5),
            ]
        )
        outputs = convert_cdr(self.cdr, self.output, modes=["deep"])
        self.assertEqual(
            [path.name for path in outputs],
            ["rimfax_00725_deep_2samp_0.0709461ns.sgy"],
        )
        with self.assertRaisesRegex(ValueError, "Unknown RIMFAX mode"):
            convert_cdr(self.cdr, self.output, modes=["medium"])

    def test_rejects_truncated_trace_without_publishing_outputs(self):
        self.write_cdr(
            [
                (0, 26, 725, 1, "0.0088646", 1, "", "", "", "", 1, ""),
                (0, 26, 725, 2, "0.0088646", 2, "", "", "", "", 1, ""),
            ]
        )
        with self.assertRaisesRegex(ValueError, "rimfax_calibrated_00725.csv:3:"):
            convert_cdr(self.cdr, self.output)
        self.assertEqual(list(self.output.iterdir()), [])
