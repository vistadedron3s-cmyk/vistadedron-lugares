# vistadedron-lugares

Datos de **"Descubrir lugares"** de VistaDeDron: lugares candidatos para volar un dron (miradores, cumbres, playas, cascadas, lagos, embalses, cabos, faros…), calculados automáticamente a partir de datos geográficos abiertos.

**No son una autorización para volar.** La idoneidad (0–100) mide solo el interés geográfico del lugar. No es un porcentaje de seguridad ni de legalidad. La app consulta las restricciones oficiales en el momento, y siempre hay que comprobar la normativa vigente.

## Cómo se generan

- `generar_candidatos.py` lee los extractos de OpenStreetMap de Geofabrik y las teselas de elevación Terrarium (AWS Open Data). Puntúa cada lugar según el relieve, el espacio abierto, los obstáculos (tendidos eléctricos, carreteras, vías de tren) y el acceso.
- El workflow `.github/workflows/generar.yml` lo ejecuta el día 2 de cada mes y publica el resultado en la rama `datos`, junto con una etiqueta `datos-AAAAMMDD-N`. Se conservan las 3 últimas etiquetas.
- La app descarga solo las teselas de 0,5° que necesita, a través de jsDelivr, con GitHub como respaldo.

Países: 40 de Europa (UE, EEE, Reino Unido, Suiza y Balcanes). Para recalcular solo algunos, se indica `[paises: AT,IT]` en el mensaje del commit.

## Licencia y atribución

- Los datos de la rama `datos` son una base de datos derivada de OpenStreetMap y se publican bajo la **Open Database License (ODbL) 1.0**. © Colaboradores de OpenStreetMap.
- Elevación: Mapzen Terrain Tiles en AWS Open Data (SRTM, GMTED, ETOPO1, EU-DEM © Copernicus y otras fuentes).
- Fronteras: Natural Earth (dominio público).
- Fotos: Wikimedia Commons. Solo la foto asignada al propio lugar (Wikidata P18 o etiqueta de Commons en OSM) y solo con licencia libre (dominio público, CC0, CC BY, CC BY-SA). Cada foto lleva su autor y su licencia.
