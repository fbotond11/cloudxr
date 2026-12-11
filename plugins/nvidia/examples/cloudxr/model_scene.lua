-- SPDX-License-Identifier: MIT
-- Small server-rendered model scene for the CloudXR LÖVR sample.

local Scene = { showTrackingDebug = false }
local DEFAULT_MODEL = "concrete_cat_statue.glb"
local PEDESTAL_X, PEDESTAL_TOP, PEDESTAL_Z = -1.4, 0.4, -3.8
local model, modelData, modelName, modelLabel
local modelX, modelY, modelZ, modelScale
local tint = { 1, 1, 1, 1 }
local actionLabel = "No action received"
local lastMessage = nil

function Scene.prepare(filename)
    filename = filename == nil and DEFAULT_MODEL or filename
    local extension = type(filename) == "string" and filename:lower():match("%.([^%.]+)$")
    if (extension ~= "glb" and extension ~= "obj") or filename:find("[/\\:]") then
        return false, "Use --model=<filename.glb or filename.obj> from the models directory."
    end

    local ok, data = pcall(lovr.data.newModelData, "models/" .. filename)
    if not ok or not data then
        return false, ("Could not load model %q: %s"):format(filename, tostring(data or "invalid model data"))
    end

    modelX, modelY, modelZ, modelScale = PEDESTAL_X, PEDESTAL_TOP, PEDESTAL_Z, 1
    if filename == DEFAULT_MODEL then
        modelLabel = "Concrete Cat Statue"
    else
        local minX, maxX, minY, maxY, minZ, maxZ = data:getBoundingBox()
        local size = math.max(maxX - minX, maxY - minY, maxZ - minZ)
        if not (size > 0 and size < math.huge) then
            return false, ("Invalid bounds for model %q"):format(filename)
        end
        modelScale = 1.2 / size
        modelX = PEDESTAL_X - (minX + maxX) * modelScale / 2
        modelY = PEDESTAL_TOP - minY * modelScale
        modelZ = PEDESTAL_Z - (minZ + maxZ) * modelScale / 2
        modelLabel = filename:gsub("%.[^.]+$", ""):gsub("_", " ")
    end

    model, modelData, modelName = nil, data, filename
    print("ModelLab: prepared " .. modelName)
    return true
end

local function receiveAction(data)
    if type(data) ~= "string" or data == lastMessage then
        return
    end
    lastMessage = data
    if data:match('"action"%s*:%s*"action_1"') then
        tint = { 0.25, 1.0, 0.35, 1 }
        actionLabel = "Action 1: green"
    elseif data:match('"action"%s*:%s*"action_2"') then
        tint = { 0.3, 0.55, 1.0, 1 }
        actionLabel = "Action 2: blue"
    end
end

local function drawRoom(pass)
    -- The room is 8 x 12 meters. The viewer initially stands near its entrance.
    for x = -4, 3 do
        for z = -10, 1 do
            local shade = (x + z) % 2 == 0 and 0.25 or 0.34
            pass:setColor(shade, shade, shade + 0.03, 1)
            pass:box(x + 0.5, -0.03, z + 0.5, 1, 0.06, 1)
        end
    end

    -- Three walls and an open entrance. These are visual geometry, not colliders.
    pass:setColor(0.68, 0.71, 0.76, 1)
    pass:box(-4.05, 1.5, -4, 0.1, 3, 12)
    pass:box(4.05, 1.5, -4, 0.1, 3, 12)
    pass:setColor(0.42, 0.49, 0.59, 1)
    pass:box(0, 1.5, -10.05, 8, 3, 0.1)

    -- Simple landmarks help make translation and changes in perspective visible.
    pass:setColor(0.85, 0.48, 0.16, 1)
    pass:box(3.5, 1.2, -3, 0.18, 2.4, 0.18)
    pass:setColor(0.18, 0.65, 0.75, 1)
    pass:box(-3.5, 1.2, -7, 0.18, 2.4, 0.18)
    pass:setColor(0.38, 0.22, 0.12, 1)
    pass:box(2.0, 0.5, -6, 1.8, 0.18, 0.6)
    pass:box(1.35, 0.21, -6, 0.14, 0.42, 0.5)
    pass:box(2.65, 0.21, -6, 0.14, 0.42, 0.5)

    -- Pedestal for the model.
    pass:setColor(0.18, 0.2, 0.24, 1)
    pass:box(PEDESTAL_X, PEDESTAL_TOP / 2, PEDESTAL_Z, 1.4, PEDESTAL_TOP, 1.4)
end

function Scene.draw(pass, lastReceivedData)
    if not model then
        model = lovr.graphics.newModel(modelData)
        modelData = nil
        print("ModelLab: loaded " .. modelName)
    end
    receiveAction(lastReceivedData)
    drawRoom(pass)

    pass:setColor(tint[1], tint[2], tint[3], tint[4])
    pass:draw(model, modelX, modelY, modelZ, modelScale)

    pass:setColor(1, 1, 1, 1)
    pass:text(modelLabel, PEDESTAL_X, 1.95, PEDESTAL_Z, 0.12)
    pass:text(actionLabel, PEDESTAL_X, 1.8, PEDESTAL_Z, 0.09)
    pass:text("CloudXR Model Lab", 0, 2.25, -9.9, 0.3)
end

return Scene
