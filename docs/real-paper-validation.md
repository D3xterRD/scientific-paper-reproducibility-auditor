# Validación con artículos reales adicionales

La ampliación contiene tres artículos reales de ecología, ingeniería energética y movilidad urbana. Se guarda aparte para poder comparar las métricas de los cinco artículos del hackathon con una evaluación externa.

| Artículo | Datos | Comprobación independiente | Ancla |
| --- | --- | --- | --- |
| Horst et al. (2022), Palmer Penguins | CSV original del paquete de los autores | 344 registros y tres especies, con 152 Adélie, 68 Chinstrap y 124 Gentoo | PDF p. 2 y p. 3, figura 2. CSV filas de datos 1–344, columna Species |
| Candanedo et al. (2017), consumo de electrodomésticos | CSV original de UCI | 19.735 lecturas y 19.734 intervalos consecutivos de 600 segundos | Ficha del conjunto en UCI. CSV filas de datos 1–19.735, columna date |
| Fanaee-T y Gama (2014), bicicletas compartidas | CSV diario y horario originales de UCI | 731 fechas diarias y 17.379 observaciones horarias. Ambas series suman 3.292.679 viajes y la suma de usuarios casuales y registrados coincide en cada fila | PDF p. 4 para las dos longitudes, p. 5 para el periodo. Archivos day.csv y hour.csv, columnas dteday, casual, registered y cnt |

Los controles de recuento, cadencia y consistencia se calcularon directamente sobre los CSV con la biblioteca estándar de Python. Las métricas de modelos, como R² o AUC, requieren reproducir el entrenamiento, las particiones y los pasos de evaluación. El control de filas no prueba esos resultados.

## Fuentes

- [Artículo de Horst et al.](https://journal.r-project.org/articles/RJ-2022-020/) y [CSV de los autores](https://raw.githubusercontent.com/allisonhorst/palmerpenguins/main/inst/extdata/penguins_raw.csv).
- [Artículo de Candanedo et al.](https://orbi.umons.ac.be/handle/20.500.12907/23357) y [datos de UCI](https://archive.ics.uci.edu/dataset/374/appliances+energy+prediction).
- [Artículo de Fanaee-T y Gama](https://repositorio.inesctec.pt/handle/123456789/3506) y [datos de UCI](https://archive.ics.uci.edu/dataset/275/bike+sharing+dataset).


## Reproducir los controles

Descarga el PDF oficial y el CSV original de los tres estudios enlazados arriba. Usa carpetas `06_Horst_Palmer_Penguins`, `07_Candanedo_Appliance_Energy` y `08_Fanaee_Bike_Sharing`. En cada una, coloca el PDF como `paper.pdf` y los CSV originales en `data/`. Usa `penguins_raw.csv`, `energydata_complete.csv`, `day.csv` y `hour.csv`, respectivamente.

```bash
python scripts/check_real_benchmark.py "/path/to/real-papers"
python -m paper_auditor.cli run "/path/to/real-papers" --out outputs/real-benchmark
```

El control independiente solo calcula estadísticas y recuentos a partir de los CSV. No interpreta las diferencias como contradicciones del artículo sin establecer el método y el alcance. La matriz de Pearson sobre las 19.735 filas de energía devuelve 0,1972775602 para electrodomésticos e iluminación y −0,2350322576 para presión y viento. La comparación con las cifras publicadas debe tener en cuenta la selección de filas y la precisión de presentación.

## Docker validation

Run `e67a42f3f399` completed the three external dossiers in 144.37 s for an estimated USD 0.019608 of API use. The old verifier emitted a false positive for Horst by copying literals into the result. Replaying the archived output now rejects that claim and preserves the independently calculated raw dimensions and missing-value count.

Run `4c5e2feffd81` completed and validated all three dossiers in 144.56 s for an estimated USD 0.019862 of API use. It used Gemini 3.5 Flash-Lite (14 recorded responses). It reproduced the energy boxplot median and whiskers (60, 10 and 170 Wh) from column Appliances, data rows 1–19,735, and both bicycle time-series row counts (17,379 hours and 731 days) from hour.csv and day.csv. The aggregate trip total remained unassessed because the source and export scopes were not proven equivalent.

In the Horst rerun an unavailable optional library stopped unrelated checks at import time. The verifier now isolates an unavailable optional model import and repeats the script once so independent claims can still be checked. Each recorded run retains its original verdicts and timing.

The isolated Horst rerun `acb4c518b6ae` completed in 43.79 s at an
estimated USD 0.004779. Its generated script ran successfully and exposed
three outputs with missing row/column provenance. The bounded repair now
passes their claim IDs and asks for the exact locations read. Outputs stay
unassessed when those locations cannot be substantiated. Results are
retained when the provider cannot complete an optional repair.

The final isolated Horst run `42159c6f8d47` validated its dossier in
46.13 s at an estimated USD 0.004955. The repaired script recalculated
344 observations, 17 variables and 336 missing values (5.7%) from rows
1–344 of `data/penguins_raw.csv`, anchored to PDF pages 2 and 8.
All three real papers thus had at least one validated numerical result
across the collection run and the separate Horst rerun. The timings
and costs correspond to separate runs. The suite passed 58 tests,
Ruff and mypy.
