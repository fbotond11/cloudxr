    -- DIRECT_KUBERNETES_MEDIA
    assert(nv_cxr.setRuntimeBooleanProperty("enable-ice", false), "Cannot disable ICE")
    assert(nv_cxr.setRuntimeInt64Property("media-port", 47998), "Cannot set media port")
    print("DIRECT_KUBERNETES_MEDIA: ICE=false, UDP=47998")
