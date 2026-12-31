import json
import unittest

from gpupeek import dcgm, health


NOW = 1_800_000_000


def metrics(*rows):
    raw = "\n".join("DCGM_FI_DEV_" + row for row in rows)
    return dcgm.parse(raw, now=NOW)


class HealthMetricsTests(unittest.TestCase):
    def test_device_and_profile_fields_have_independent_units_and_coverage(self):
        readings = dcgm.parse("""
DCGM_FI_DEV_GPU_UTIL_RATIO{gpu="0"} 0.4
DCGM_FI_PROF_TENSOR_UTIL_RATIO{gpu="0"} 0.25
DCGM_FI_PROF_PIPE_TENSOR_ACTIVE{gpu="1"} 0.75
DCGM_FI_PROF_GR_ENGINE_ACTIVE{gpu="1"} 1.01
DCGM_FI_PROF_DRAM_ACTIVE{gpu="1"} 0
DCGM_FI_PROF_PCIE_RX_BYTES{gpu="0"} 120000
DCGM_FI_PROF_PCIE_RX_BYTES_PER_SECOND{gpu="1"} 30000
DCGM_FI_DEV_GPU_ENERGY_JOULES_TOTAL{gpu="0"} 5
DCGM_FI_DEV_TOTAL_ENERGY_CONSUMPTION{gpu="1"} 7500
DCGM_FI_DEV_SM_CLOCK{gpu="0"} 1500
DCGM_FI_DEV_SM_CLOCK_HERTZ{gpu="1"} 1000000000
DCGM_FI_DEV_MEMORY_TEMP_CELSIUS{gpu="0"} 63
DCGM_FI_DEV_MEMORY_TEMP{gpu="1"} 70
DCGM_FI_DEV_ROW_REMAP_FAILED{gpu="0"} 1
DCGM_FI_DEV_ROW_REMAP_FAILED{gpu="1"} 3
DCGM_FI_DEV_PCIE_REPLAY_TOTAL{gpu="0"} 0.5
DCGM_FI_DEV_MEMORY_UTIL_RATIO{gpu="1"} 0.11
DCGM_FI_DEV_MEM_COPY_UTIL{gpu="1"} 8
DCGM_FI_DEV_UNCORRECTABLE_REMAPPED_ROWS{gpu="0"} 2
""")
        perf = health.summarize({"nodes": [{"total": 2, "devices": readings}]})["performance"]
        self.assertEqual(perf["tensorUtil"], {"count": 2, "value": 0.5})
        self.assertEqual(perf["pcieRx"], {"count": 2, "value": 150000})
        self.assertEqual(perf["smClockHz"]["value"], 1.25e9)
        self.assertEqual(perf["memoryTempC"]["value"], 70)
        self.assertEqual(perf["dramUtil"], {"count": 1, "value": 0})
        self.assertEqual(perf["memoryUtil"]["value"], 0.11)
        self.assertEqual(perf["energyJoules"]["value"], 12.5)
        self.assertEqual(perf["remapFailed"], {"count": 1, "value": 1})
        self.assertEqual(perf["uncorrectableRows"]["value"], 2)
        self.assertNotIn("pcieReplays", perf)
        self.assertNotIn("engineUtil", perf)

    def test_normalizes_health_fields_and_prefers_physical_and_current_names(self):
        rows = (
            'XID_ERROR{gpu="0",pod="train"} 62',
            'XID_ERRORS{gpu="0",err_code="79"} 79',
            'XID_ERROR{gpu="0",err_code="31"} 31',
            'ECC_SBE_VOL_TOTAL{gpu="0"} 2',
            'ECC_DBE_VOL_TOTAL{gpu="0"} 0',
            'POWER_VIOLATION{gpu="0"} 3000000000',
            'GPU_POWER_THROTTLE_SECONDS_TOTAL{gpu="0"} 4.5',
            'THERMAL_VIOLATION{gpu="0"} 1250000000',
            'GPU_THERMAL_THROTTLE_SECONDS_TOTAL{gpu="1"} 0',
            'XID_ERRORS{gpu="1"} 0',
            'XID_ERROR{gpu="2",pod="train"} 62',
            'XID_ERRORS{gpu="2",err_code="79"} 79',
        )
        for order in (rows, tuple(reversed(rows))):
            report, zero, physical = metrics(*order)
            self.assertEqual(report["xid"], 31)
            self.assertEqual(report["eccSbe"], 2)
            self.assertEqual(report["eccDbe"], 0)
            self.assertEqual(report["powerThrottleSeconds"], 4.5)
            self.assertEqual(report["thermalThrottleSeconds"], 1.25)
            self.assertEqual(zero["thermalThrottleSeconds"], 0)
            self.assertEqual(zero["xid"], 0)
            self.assertNotIn("eccSbe", zero)
            self.assertEqual(physical["xid"], 79)

    def test_sentinels_and_invalid_values_are_missing(self):
        (device,) = metrics(
            'GPU_UTIL_RATIO{gpu="0"} 0',
            'XID_ERROR{gpu="0"} 2147483634',
            'ECC_SBE_VOL_TOTAL{gpu="0"} 9223372036854775794',
            'ECC_DBE_VOL_TOTAL{gpu="0"} 1.5',
            'GPU_POWER_THROTTLE_SECONDS_TOTAL{gpu="0"} 140737488355330',
            'POWER_VIOLATION{gpu="0"} 9.223372036854776e+18',
            'THERMAL_VIOLATION{gpu="0"} -1',
            'GPU_THERMAL_THROTTLE_SECONDS_TOTAL{gpu="0"} NaN',
            'POWER_USAGE{gpu="0"} +Inf',
        )
        self.assertEqual(device, dict(id=0, pod="", util=0))

    def test_conflicting_mig_and_stale_health_are_excluded(self):
        devices = metrics(
            'XID_ERRORS{gpu="0"} 31',
            'XID_ERRORS{gpu="0"} 79',
            f'ECC_SBE_VOL_TOTAL{{gpu="1"}} 4 {(NOW - 91) * 1000}',
            'GPU_THERMAL_THROTTLE_SECONDS_TOTAL{gpu="2",GPU_I_ID="1"} 9',
            f'XID_ERRORS{{gpu="3"}} 0 {NOW * 1000}',
        )
        self.assertEqual([device["id"] for device in devices], [0, 2, 3])
        self.assertTrue(devices[0]["conflict"])
        self.assertTrue(devices[1]["mig"])
        report = health.summarize({"nodes": [{"total": 4, "devices": devices}]})
        self.assertEqual(report["deviceCount"], 1)
        self.assertEqual((report["xidCount"], report["xidGpus"]), (1, 0))
        self.assertEqual((report["eccSbeCount"], report["eccSbeTotal"]), (0, None))
        self.assertEqual(
            (report["thermalThrottleCount"], report["thermalThrottleSeconds"]), (0, None)
        )

    def test_bad_health_timestamps_do_not_discard_fresh_readings_or_identity(self):
        rows = (
            f'GPU_UTIL_RATIO{{gpu="0",Hostname="node",UUID="GPU-0"}} 0 {NOW * 1000}',
            'BOARD_POWER_WATTS{gpu="0",Hostname="node",UUID="GPU-0"} 0',
            'XID_ERRORS{gpu="0",Hostname="old-node",UUID="GPU-old",pod="old"} '
            f"79 {(NOW - 91) * 1000}",
            f'ECC_DBE_VOL_TOTAL{{gpu="0",UUID="GPU-0",GPU_I_ID="1"}} 1 {(NOW + 6) * 1000}',
            'GPU_POWER_THROTTLE_SECONDS_TOTAL{gpu="0",UUID="GPU-old"} 2 invalid',
            'POWER_VIOLATION{gpu="0",UUID="GPU-0"} 0',
        )
        for order in (rows, tuple(reversed(rows))):
            (device,) = metrics(*order)
            self.assertEqual(
                device,
                dict(
                    id=0,
                    pod="",
                    uuid="GPU-0",
                    sampleAt=NOW,
                    util=0,
                    watts=0,
                    powerThrottleSeconds=0,
                ),
            )

    def test_fresh_health_timestamps_do_not_age_the_workload_clock(self):
        devices = metrics(
            f'XID_ERROR{{gpu="0"}} 79 {(NOW - 60) * 1000}',
            f'GPU_UTIL_RATIO{{gpu="0"}} 0 {NOW * 1000}',
            f'ECC_SBE_VOL_TOTAL{{gpu="1"}} 0 {(NOW - 60) * 1000}',
            'GPU_UTIL_RATIO{gpu="1"} 0',
            f'GPU_THERMAL_THROTTLE_SECONDS_TOTAL{{gpu="2"}} 1 {(NOW - 60) * 1000}',
        )
        self.assertEqual(devices[0]["sampleAt"], NOW)
        self.assertNotIn("sampleAt", devices[1])
        self.assertNotIn("sampleAt", devices[2])
        report = health.summarize({"nodes": [{"total": 3, "devices": devices}]})
        self.assertEqual(report["utilCount"], 2)
        self.assertEqual(report["xidGpus"], 1)
        self.assertEqual(report["eccSbeTotal"], 0)
        self.assertEqual(report["thermalThrottleSeconds"], 1)
        self.assertEqual(report["oldestSampleAt"], NOW)

    def test_supplemental_expiry_follows_the_selected_value_in_either_order(self):
        rows = (
            f'XID_ERRORS{{gpu="0"}} 79 {(NOW - 60) * 1000}',
            'XID_ERROR{gpu="0"} 31',
            f'SM_CLOCK_HERTZ{{gpu="0",pod="p"}} 1000000000 {(NOW - 50) * 1000}',
            f'SM_CLOCK{{gpu="0"}} 1500 {(NOW - 10) * 1000}',
            f'ECC_SBE_VOL_TOTAL{{gpu="0"}} 4 {(NOW - 20) * 1000}',
            f'ECC_SBE_VOL_TOTAL{{gpu="0"}} 4 {(NOW - 30) * 1000}',
            f'XID_ERROR{{gpu="1"}} 31 {(NOW - 80) * 1000}',
            f'XID_ERROR{{gpu="1"}} 79 {(NOW - 70) * 1000}',
        )
        for order in (rows, tuple(reversed(rows))):
            device, conflict = metrics(*order)
            self.assertEqual(device["xid"], 31)
            self.assertEqual(device["smClockHz"], 1.5e9)
            self.assertEqual(
                device["supplementalExpiresAt"], {"smClockHz": NOW + 80, "eccSbe": NOW + 60}
            )
            self.assertTrue(conflict["conflict"])
            self.assertNotIn("supplementalExpiresAt", conflict)

    def test_device_coverage_expires_only_after_the_last_metric(self):
        devices = metrics(
            f'XID_ERROR{{gpu="0"}} 31 {(NOW - 80) * 1000}',
            f'SM_CLOCK{{gpu="0"}} 1200 {(NOW - 60) * 1000}',
            f'ECC_DBE_VOL_TOTAL{{gpu="1"}} 4 {(NOW - 70) * 1000}',
            'SM_CLOCK{gpu="1"} 1500',
            f'XID_ERROR{{gpu="2"}} 79 {(NOW - 89) * 1000}',
        )
        devices[-1]["provisional"] = True
        report = health.summarize({"nodes": [{"total": 3, "devices": devices}]})
        self.assertNotIn("telemetryExpiresAt", report)
        self.assertEqual(report["supplementalExpiresAt"]["xid"], NOW + 10)
        self.assertEqual(report["deviceExpiries"], [NOW + 30])
        health.expire_supplemental(report, NOW + 10)
        self.assertEqual((report["deviceCount"], report["xidCount"]), (2, 0))
        self.assertEqual(report["eccDbeTotal"], 4)
        health.expire_supplemental(report, NOW + 30)
        self.assertEqual((report["deviceCount"], report["eccDbeCount"]), (1, 0))
        self.assertNotIn("performance", report)
        self.assertNotIn("deviceExpiries", report)
        health.expire_supplemental(report, NOW + 40)
        self.assertEqual(report["deviceCount"], 1)


class HealthSummaryTests(unittest.TestCase):
    def test_weighted_metrics_have_independent_and_intersecting_coverage(self):
        devices = [
            dict(util=0, used=80, capacity=100, watts=40, temperature=50, xid=0),
            dict(util=0.25, used=40, capacity=300, watts=150, temperature=75, xid=79, eccSbe=2),
            dict(util=0.5, used=39, temperature=0, nvlink=1e9, eccSbe=3, thermalThrottleSeconds=2),
            dict(watts=200, used=2, capacity=1, nvlink=0, eccDbe=0, powerThrottleSeconds=0),
            dict(util=1, watts=0, used=0, capacity=0, xid=31, thermalThrottleSeconds=0),
        ]
        report = health.summarize(
            dict(
                nodes=[
                    dict(total=3, allocated=2, free=1, verified=True, devices=devices[:3]),
                    dict(total=3, allocated=1, free=2, verified=False, devices=devices[3:]),
                ]
            )
        )
        self.assertEqual(
            report,
            dict(
                gpuCount=6,
                allocated=3,
                free=3,
                verifiedGpus=3,
                deviceCount=5,
                provisionalGpus=0,
                utilCount=4,
                utilSum=175,
                utilPct=43.75,
                memoryCount=2,
                memoryUsed=120,
                memoryCapacity=400,
                memoryPct=30,
                powerCount=4,
                powerW=390,
                activeGpus=3,
                activePowerCount=2,
                activePowerW=150,
                wattsPerActiveGpu=75,
                temperatureCount=3,
                maxTempC=75,
                nvlinkCount=2,
                nvlinkBytesPerSecond=1e9,
                xidCount=3,
                xidGpus=2,
                eccSbeCount=2,
                eccSbeTotal=5,
                eccDbeCount=1,
                eccDbeTotal=0,
                powerThrottleCount=1,
                powerThrottleSeconds=0,
                thermalThrottleCount=2,
                thermalThrottleSeconds=2,
            ),
        )

    def test_settling_placement_is_separate_from_exporter_failure(self):
        devices = [dict(provisional=True), dict(watts=0, util=0)]
        row = health.summarize(dict(nodes=[dict(total=2, provisional=True, devices=devices)]))
        self.assertEqual((row["provisionalGpus"], row["verifiedGpus"]), (1, 0))
        self.assertEqual((row["deviceCount"], row["utilCount"]), (1, 1))

    def test_cached_and_ambiguous_measurements_do_not_inflate_current_coverage(self):
        fresh = dict(util=0, watts=0, temperature=0, used=0, capacity=10, pod="secret-workload")
        node = dict(
            name="secret-node",
            jobs=[dict(user="secret-user")],
            total=1,
            allocated=0,
            free=1,
            verified=True,
            devices=[fresh],
        )
        report = health.summarize(
            dict(
                cluster="secret-cluster",
                nodes=[
                    node,
                    dict(node, cachedAt=0),
                    dict(node, pending=True),
                    dict(node, stale=True),
                    dict(node, shared=True),
                    dict(node, uncertain=True),
                    dict(node, reason="Shared / MIG"),
                    dict(node, devices=[dict(fresh, identityConflict=True, conflict=True)]),
                    dict(node, provisional=True),
                ],
            )
        )
        self.assertNotIn("secret", json.dumps(report, allow_nan=False))
        self.assertEqual(report["gpuCount"], 6)
        self.assertEqual(report["free"], 6)
        self.assertEqual(report["deviceCount"], 2)
        self.assertEqual(report["verifiedGpus"], 1)
        self.assertEqual((report["powerCount"], report["powerW"]), (2, 0))
        self.assertEqual((report["temperatureCount"], report["maxTempC"]), (2, 0))
        self.assertEqual((report["activeGpus"], report["wattsPerActiveGpu"]), (0, None))

    def test_no_reading_standalone_and_partial_counts(self):
        no_telemetry = dict(devices=[dict(util=float("nan"), watts=float("inf"))])
        result = health.summarize(dict(standalone=True, nodes=[no_telemetry]))
        self.assertIsNone(result["allocated"])
        self.assertIsNone(result["free"])
        self.assertEqual(result["deviceCount"], 0)
        self.assertEqual(result["gpuCount"], 1)
        self.assertEqual(result["nvlinkCount"], 0)
        for field in (
            "utilPct",
            "utilSum",
            "memoryUsed",
            "memoryCapacity",
            "memoryPct",
            "powerW",
            "nvlinkBytesPerSecond",
            "maxTempC",
            "xidGpus",
            "eccSbeTotal",
        ):
            self.assertIsNone(result[field], field)
        json.dumps(result, allow_nan=False)
        pending = health.summarize(
            dict(
                partial=1,
                nodes=[
                    dict(
                        total=2,
                        free=1,
                        allocated=1,
                        devices=[dict(util=0, watts=0)],
                    )
                ],
            )
        )
        self.assertEqual((pending["gpuCount"], pending["allocated"], pending["free"]), (2, 1, 1))
        self.assertEqual(pending["deviceCount"], 0)
        self.assertIsNone(pending["powerW"])
