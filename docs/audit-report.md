# Auditoría técnica del Scientific Paper Reproducibility Auditor

## Correcciones a los resultados existentes

| Hallazgo reproducido | Cambio verificado |
| --- | --- |
| Cohen comparó una tasa de un subconjunto de 805 casos con cálculos sobre 1.005. Parsons comparó el análisis de supervivencia de 90 tumores con una cohorte de 149. | El comparador descarta tasas cuando detecta un denominador incompatible. Los dos casos de la corrida anterior se rechazaron al reevaluar sus valores guardados con el código nuevo. |
| Los porcentajes serializados como texto podían desaparecer de una comparación compuesta. | Los porcentajes y números escritos como texto cuentan en la comparación. Una métrica faltante, no finita o ambigua impide el veredicto. |
| El validador aceptaba identificadores en páginas distintas, citas sin ubicación y secciones reconocidas dentro de una línea de texto. | Verifica el archivo y la ubicación del identificador, exige una referencia localizada y comprueba encabezados completos y únicos, así como identificadores de afirmaciones sin duplicados. |

## Nuevos defectos y regresiones

| Hallazgo reproducido | Cambio verificado |
| --- | --- |
| Dos suplementos con el mismo prefijo normalizado compartían identificadores y rutas de imagen. | El prefijo de los suplementos incorpora un hash de la ruta. Se conservó el formato de los identificadores de `paper.pdf`. |
| La reutilización por nombre de carpeta podía mezclar fuentes nuevas con resultados viejos. | El CLI recompone cada etapa desde los insumos actuales. `--force` sigue siendo aceptado para compatibilidad. |
| Algunas carpetas auxiliares se trataban como artículos. Una ruta de salida aparentemente externa podía resolverse al directorio de entrada del artículo. | La detección comparte el criterio de PDF principal con la ingesta. Se rechazan tanto las salidas anidadas dentro de un artículo como las rutas que colisionan al añadir el nombre del artículo. |
| Los resultados JSON del sandbox podían contener claves repetidas, números no finitos, profundidades inesperadas o múltiples bloques. | Se exige un solo bloque JSON acotado, con claves únicas y números finitos. Las entradas ambiguas o inválidas quedan sin veredicto. |
| Gemini no recurría al siguiente modelo cuando el primero respondía JSON que incumplía el esquema. | La validación se hace antes de aceptar cada respuesta. Se conserva la contabilidad de las llamadas fallidas que devolvieron tokens facturables. |
| El error de un artículo detenía la colección y podía impedir guardar el informe. | El CLI intenta los artículos restantes, registra los fallos y devuelve un código distinto de cero si el resultado es parcial. |

## Pruebas realizadas

- 36 pruebas de regresión e integración local, Ruff y mypy. Las pruebas con Gemini simulado no requieren llamadas reales.
- 10.000 combinaciones numéricas con denominadores compatibles e incompatibles, métricas faltantes y alias ambiguos.
- 4.001 respuestas del protocolo del sandbox, entre válidas, truncadas, repetidas, profundas y sobredimensionadas.
- Ingesta sintética de 24 páginas, 200.000 filas CSV y 20.000 filas en cuatro hojas de Excel. Se comprobó que un libro corrupto quedara registrado como error sin detener la ingesta.
- Ingesta nueva de los cinco artículos del reto. Los cinco dossiers previos pasaron el nuevo validador estructural cuando se volvieron a revisar, y sus dos comparaciones entre cohortes distintas dejaron de ser admisibles.

## Alcance pendiente

Las comparaciones numéricas ayudan a comprobar compatibilidad cuando el resultado identifica el denominador. La identidad de una cohorte y la independencia de un cálculo desde una tabla agregada siguen requiriendo evidencia adicional. Los límites del protocolo JSON se aplican al interpretar la salida. El volumen de texto emitido por un proceso antes de interpretarlo y la escritura concurrente sobre una misma carpeta de salida quedaron fuera de las pruebas de carga. El README especifica una carpeta distinta por ejecución concurrente.

Las pruebas de carga sintéticas se pueden repetir con python scripts/stress_audit.py.

## Corrida Docker 35dcfea27f47 y seguimiento

Los cinco dossiers y el resumen se generaron en 185,08 s. El costo estimado fue de USD 0,036257. El informe registró 7 Verified, 1 Contradicted y 39 Cannot be assessed. Las comparaciones entre cohortes distintas de Cohen y Parsons quedaron sin evaluar.

En Mathys, el script sumó 70.346 a partir de seis grupos de una tabla resumida. La comparación con el total de 80.660 no estableció cobertura completa. El comparador actual deja sin evaluar las diferencias en totales de alcance. Al volver a evaluar la salida guardada del sandbox, el veredicto cambió a Cannot be assessed en la prueba de regresión. El informe original se conserva. La corrida posterior dd08236d3725 terminó en 191,91 s con un costo estimado de USD 0,032401. No emitió contradicciones. Reveló una verificación parcial en Mathys al aprobar la afirmación compuesta a partir de los 48 participantes, con el total de transcriptomas sin calcular. El segundo arreglo exige cubrir cada cifra extraída. El reprocesamiento de las dos salidas reales de Mathys produjo Cannot be assessed en ambos casos.

## Corrida Docker final

La corrida **390e9c62dfba** generó y validó los cinco dossiers y el resumen. Tiempo total **290,95 s**. Costo estimado **USD 0,034943**. Se completaron las cinco verificaciones y sus controles sin insumos en Docker. El sistema emitió 4 Verified, 0 Contradicted y 52 Cannot be assessed.

La afirmación compuesta de Mathys sobre 80.660 transcriptomas de 48 participantes quedó como Cannot be assessed. Las comprobaciones de Cohen sobre 805 casos y Parsons sobre 18 de 149 casos también quedaron sin evaluar. Se preservaron los archivos originales de las corridas.

## Cambios derivados de la rúbrica

La revisión actual comprueba las citas textuales contra el índice y exige localizadores de
datos para los veredictos calculados. Los localizadores incluyen hoja, filas y columnas,
o un objeto R y sus columnas. Se descartan copias de estadísticas agregadas detectadas y
se comprueban las cifras que aparecen en el texto de la afirmación. Una discrepancia visual
sin corroboración se documenta para revisión.

El CLI guarda dossiers parciales incluso cuando falla una etapa. También genera un resumen
determinista de contingencia si la síntesis no está disponible. Se corrigió el recuento de
registros CSV con saltos de línea entre comillas y la detección de colecciones con un PDF
de portada. El extractor distribuye las imágenes de OCR entre páginas distintas y registra
qué páginas se adjuntaron. La planificación excluye muestras de celdas y categorías y la
reparación excluye la salida bruta del sandbox.

El caso sintético de instalación documentado en la auditoría admite la ejecución directa
desde src en Windows. El README también incluye comandos para Linux y macOS. En documentos
largos se conserva un presupuesto de contexto y se declara la cobertura. El costo registrado
sigue siendo una estimación de API.

### Provider outage and bounded recovery

Docker run `6f8869a3630f` completed four of five papers. The Cohen data/code
stage recorded Gemini 503 and 504 errors and emitted a partial dossier.
The collection summary was saved. All 54 claims were classified as Cannot
be assessed. Wall time was 315.63 seconds and estimated cost USD 0.029210.

The Gemini client now retries the first model that returns HTTP 502, 503,
or 504 once after the regular model chain fails. A two-second delay precedes
this attempt. Both successful retry and persistent outage are covered by
regression tests. The suite passed 43 tests, Ruff and mypy.

The isolated Cohen recovery `a9eb81766795` completed in Docker in 37.06 s
(estimated USD 0.006645), with no provider errors. The dossier passed
structural validation. The two automated contradictions require manual
review. The age comparison used a different calculation than the reported
median, and the concordance check did not establish equivalence with the
paper's matching procedure. The rerun is separate from the collection benchmark.

### Method-equivalence checks

The earlier isolated Cohen run exposed an age-range check that truncated
minimum and maximum values and a concordance check that compared mutation
representations as raw strings. The updated auditor detected both operations
in the archived verification script and classified both claims as Cannot be
assessed when replaying the original sandbox results.

Other contradictions must pass a separate method review grounded in an
indexed source quote. Regression tests check that a true mismatch on a
synthetic solar-energy total can remain decisive, while a rejected method,
an invalid quote or an unavailable reviewer results in abstention. These
checks reduce known failure modes and do not establish equivalence for
arbitrary generated code.

A complete Docker collection run with the separate method-review gate,
`7426f8f18fb9`, finished in 239.28 s (estimated USD 0.041837). All five
dossiers and the collection summary passed validation. It reported 1
Verified, 0 Contradicted and 52 Cannot be assessed. The subsequent static
method and contiguous-row safeguards were evaluated independently.

Three synthetic out-of-collection papers ran in Docker under `8e28af4e142a`
in 31.83 s (estimated USD 0.003786). They exposed dropped quantities such as
30 birds and 48 kWh and a failure to distinguish physical totals from cohort
counts. After correction, replay of the original sandbox results verified the
wetland bird total, contradicted the synthetic solar-energy total (42 kWh
calculated versus 48 kWh reported), and kept the soil-retention claim
unassessed because the raw measurements were withheld. The solar replay
included live method review. These are synthetic tests with known answers.

### Final acceptance runs

- Starter collection `7eba0383377f`: five complete dossiers and a collection
  summary in 141.53 s at an estimated USD 0.033952. All outputs and the five
  Docker controls passed validation. The auditor reported 54 Cannot be
  assessed. The collection result shows low decisive coverage.
- Synthetic holdout `f629ef110021`: three complete dossiers and a collection
  summary in 30.52 s at an estimated USD 0.004111. The system reproduced the
  30-bird count and found 42 kWh in the meter data against 48 kWh reported.
  It abstained on the soil median without raw observations.
- The holdout exposed a mixed claim that linked the bird count to sampling
  at dawn. The numeric evidence supports the count. After a separate protocol
  guard was added, replay classified the two claims involving the observation
  schedule as Cannot be assessed and preserved Verified for the bird total.
  This adjustment was checked by replay against the saved Docker data.

### Real-paper coverage

The expanded collection verified the energy boxplot median and whiskers
and both bicycle time-series row counts in Docker run `4c5e2feffd81`.
It also exposed a literal result in the older penguins run and an
optional-library import failure in the new one. The new guards reject the
literal result, require independent support for citations, and recover
unrelated calculations after an unavailable optional import.
See [the benchmark report](real-paper-validation.md).
