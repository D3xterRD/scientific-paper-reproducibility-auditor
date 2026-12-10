import csv
import itertools
import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from statistics import correlation

root = Path(sys.argv[1])
def rows(folder, name):
    with open(root / folder / "data" / name, encoding="utf-8-sig", newline="") as file:
        return list(csv.DictReader(file))

penguins = rows("06_Horst_Palmer_Penguins", "penguins_raw.csv")
species = Counter(row["Species"].split()[0].title() for row in penguins)
energy = rows("07_Candanedo_Appliance_Energy", "energydata_complete.csv")
dates = [datetime.fromisoformat(row["date"]) for row in energy]
pairs = {
    "appliances_lights": ("Appliances", "lights"),
    "pressure_wind": ("Press_mm_hg", "Windspeed"),
}
pearson = {
    key: correlation(
        [float(row[first]) for row in energy], [float(row[second]) for row in energy]
    )
    for key, (first, second) in pairs.items()
}
intervals = Counter((end - start).total_seconds() for start, end in itertools.pairwise(dates))
bike = {
    name: rows("08_Fanaee_Bike_Sharing", f"{name}.csv") for name in ("day", "hour")
}
assert len(penguins) == 344 and sorted(species.values()) == [68, 124, 152]
assert len(energy) == 19735 and intervals == {600.0: 19734}
assert [len(bike[name]) for name in ("day", "hour")] == [731, 17379]
assert all(int(r["casual"]) + int(r["registered"]) == int(r["cnt"]) for group in bike.values() for r in group)
print(json.dumps({
    "penguins": {"rows": len(penguins), "species": species},
    "energy": {"rows": len(energy), "seconds_between_readings": intervals,
               "first": str(dates[0]), "last": str(dates[-1]), "pearson": pearson},
    "bike": {name: {"rows": len(group), "first": group[0]["dteday"],
                    "last": group[-1]["dteday"], "total": sum(int(r["cnt"]) for r in group)}
             for name, group in bike.items()}
}, indent=2))


