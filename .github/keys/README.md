# Clave de firma de prueba (AOSP testkey)

`testkey.pk8` es la clave privada RSA **pública y de prueba** de AOSP
(`build/make/target/product/security/testkey.pk8`, rama `lineage-17.1`).
Su SHA-256 es:

```
495675d32e89a149d5abe191f4e9c0e218b9068714e9b53a7c91e164a0741a23
```

Solo se usa para re-firmar OTAs compiladas con `test-keys` (variant
`userdebug`) después de quitar `compatibility.zip`. No es una clave secreta:
todo el mundo puede consultarla en el repositorio de AOSP/LineageOS.

Origen:
https://github.com/LineageOS/android_build/blob/lineage-17.1/target/product/security/testkey.pk8
