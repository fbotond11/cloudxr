# CloudXR mérési rendszer: natív, Docker, Kubernetes és KubeVirt változatok

Ez a repó a szakdolgozathoz készült mérőrendszer forráskódját tartalmazza. Az alap az
NVIDIA [cloudxr-lovr-sample](https://github.com/NVIDIA/cloudxr-lovr-sample) 1.4.0-s
kiadása (MIT licenc, lásd `LICENSE`); a git-történetben az eredeti NVIDIA-kiadások
után következik a saját módosításokat tartalmazó commit. A mérési eredmények, a
CloudXR SDK/Runtime binárisai és a nagy 3D-modellek nincsenek a repóban.

## Felépítés

| Könyvtár | Tartalom |
| --- | --- |
| `docker/measurements/` | Mérésgyűjtő: Python collector és SQLite-séma (`collector.py`), elemzés és összevetés (`analysis.py`, `compare.py`), host-, hálózati-, Kubernetes-, Linux- és Windows-próbák, a műszerezett CloudXR.js kliens (`client/`), nginx-sablonok, tesztek |
| `docker/measurements/profiles/` | Kliens-, hálózati- és szerverprofilok (Quest 3 headset, Redmi Note 9T telefon, asztali IWER-emulátor; Ethernet, Wi-Fi, 5G, VPN) |
| `docker/` | A szerver Docker-image-e (`Dockerfile`, `entrypoint.sh`), Kubernetes-változat (`Dockerfile.kubernetes`), compose-fájlok, webes kliens buildje |
| `native/` | Natív Linux- és Windows-futtatás közös mérőlogikával (`measurement_common.py`) |
| `k8s/hsnxr/` | A labor GPU-szerverének vezérlése (`cxr.sh`): változatváltás, GPU nvidia/vfio-pci kapcsolása, `cxr-linux` minikube-pod és a KubeVirt alatt futó Windows 11 VM jegyzékfájljai |
| `plugins/nvidia/examples/cloudxr/` | A LÖVR-jelenet módosításai és a modellbetöltő (`model_scene.lua`) |

## Változatok

| Változat | Futtatókörnyezet | WSS port | Media (UDP) |
| --- | --- | --- | --- |
| `native` | közvetlenül a Linux hoston | 18082 | 47998 |
| `docker` | Docker-konténer | 18082 | 47998 |
| `linux` | `cxr-linux` minikube-profil, pod | 28082 | 48998 |
| `windows` | KubeVirt Windows 11 VM, GPU-átadással (VFIO) | 38082 | 49998 |

A szerveren egyetlen GPU van, ezért egyszerre csak egy változat fut:

```bash
sh k8s/hsnxr/cxr.sh status
sh k8s/hsnxr/cxr.sh native|docker|linux|windows|off
```

## Külső függőségek

- NVIDIA CloudXR Runtime 6.2.3 és CloudXR.js 6.2.0 (az NVIDIA-tól külön tölthető le)
- A mérésekhez használt 3D-modellek a Poly Havenről (CC0), lásd
  `plugins/nvidia/examples/cloudxr/models/SOURCE.md`; a repóban csak a kis
  `concrete_cat_statue.glb` és a `.mtl` fájlok vannak
