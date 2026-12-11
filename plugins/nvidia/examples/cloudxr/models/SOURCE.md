# Model sources

The nine OBJ models and their MTL files come from the
[source repository at `1b86e96`](https://github.com/zoli0/cloudxr-5g-remote-rendering/tree/1b86e96b54e9fc9ea0bf48ebe1fc14f54d4ef28d/models).
`Ship_Large.mtl` is named to match the reference in `ship_large.obj` on
case-sensitive filesystems. The source repository identifies this model as the
CloudXR 4.0.1 sample model.

The OBJ loader uses `Kd` and `map_Kd` for diffuse materials. The eight 4K color
textures in `textures/` come from [Poly Haven](https://polyhaven.com/license).
The three Dutch Ship color PNGs were converted to 8-bit RGB for LÖVR.
The original MTL files also preserve the source references for other material maps.

- [Carved Wooden Elephant](https://polyhaven.com/a/carved_wooden_elephant)
- [Coast Rocks 05](https://polyhaven.com/a/coast_rocks_05)
- [Concrete Cat Statue](https://polyhaven.com/a/concrete_cat_statue)
- [Dutch Ship Large 01](https://polyhaven.com/a/dutch_ship_large_01)
- [Othonna Cerarioides](https://polyhaven.com/a/othonna_cerarioides)
- [Searsia Lucida](https://polyhaven.com/a/searsia_lucida)

`concrete_cat_statue.glb` is the prepared scene's default model. The OBJ files
are scaled to fit the pedestal in the CloudXR scene using their model bounds.
