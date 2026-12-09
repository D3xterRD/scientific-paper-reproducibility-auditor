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

- 35 pruebas de regresión e integración local, Ruff y mypy. Las pruebas con Gemini simulado no requieren llamadas reales.
- 10.000 combinaciones numéricas con denominadores compatibles e incompatibles, métricas faltantes y alias ambiguos.
- 4.001 respuestas del protocolo del sandbox, entre válidas, truncadas, repetidas, profundas y sobredimensionadas.
- Ingesta sintética de 24 páginas, 200.000 filas CSV y 20.000 filas en cuatro hojas de Excel. Se comprobó que un libro corrupto quedara registrado como error sin detener la ingesta.
- Ingesta nueva de los cinco artículos del reto. Los cinco dossiers previos pasaron el nuevo validador estructural cuando se volvieron a revisar, y sus dos comparaciones entre cohortes distintas dejaron de ser admisibles.

## Alcance pendiente

Las comparaciones numéricas ayudan a comprobar compatibilidad cuando el resultado identifica el denominador. La identidad de una cohorte y la independencia de un cálculo desde una tabla agregada siguen requiriendo evidencia adicional. Los límites del protocolo JSON se aplican al interpretar la salida. El volumen de texto emitido por un proceso antes de interpretarlo y la escritura concurrente sobre una misma carpeta de salida quedaron fuera de las pruebas de carga. El README especifica una carpeta distinta por ejecución concurrente.

Las pruebas de carga sintéticas se pueden repetir con python scripts/stress_audit.py.

## Corrida Docker 35dcfea27f47 y seguimiento

Los cinco dossiers y el resumen se generaron en 185,08 s. El costo estimado fue de USD 0,036257. El informe registró 7 Verified, 1 Contradicted y 39 Cannot be assessed. Las comparaciones entre cohortes distintas de Cohen y Parsons quedaron sin evaluar.

En Mathys, el script sumó 70.346 a partir de seis grupos de una tabla resumida. La comparación con el total de 80.660 no estableció cobertura completa. El comparador actual deja sin evaluar las diferencias en totales de alcance. Al volver a evaluar la salida guardada del sandbox, el veredicto cambió a Cannot be assessed en la prueba de regresión. El informe original se conserva. Queda pendiente medir esta corrección con otra corrida completa de Docker.
