"""Synthetic rows for tests that exercise the interfaces of unpublished partitions."""


def claims(partition):
    count = {"validation": 12, "holdout": 24}[partition]
    return [
        [
            f"fixture-{partition}-{i}",
            "演练",
            f"演练单 {partition}-{i}，金额 {100 + i} 元。",
            ("ready", "supply", "review", "archive")[i % 4],
            100 + i,
        ]
        for i in range(count)
    ]
