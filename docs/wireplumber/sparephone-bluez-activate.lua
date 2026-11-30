-- sparephone, DESIGN ONLY (not installed): activate the phone's bluez device
-- even when the bluez monitor first reports it disconnected.
--
-- WirePlumber 0.5.18 create-device.lua deactivates a device whose
-- api.bluez5.connection is not "connected" and never looks at it again; the
-- SPA monitor does not re-emit the object when the phone reconnects, so the
-- phone never gets a bluez_card until wireplumber restarts. This hook runs
-- before create-device and, for the phone's address only, makes it take the
-- "activate" branch, as earlier versions did.
--
-- The address comes from the component arguments (machine-local config), never
-- from this file, and is never logged.

log = Log.open_topic ("s-monitors-bluez")

local args = ...
args = args and args:parse (1) or {}
local want = args["address"] and string.upper (args["address"]) or nil
if not want then
  log:warning ("sparephone-bluez-activate: no address argument; doing nothing")
end

SimpleEventHook {
  name = "sparephone/bluez-activate-phone",
  after = "monitor/bluez/name-device",
  before = "monitor/bluez/create-device",
  interests = {
    EventInterest {
      Constraint { "event.type", "=", "create-bluez-device" },
    },
  },
  execute = function (event)
    if not want then return end
    local p = event:get_data ("device-properties")
    if not p then return end
    local addr = p["api.bluez5.address"]
    if addr == nil or string.upper (addr) ~= want then return end
    local conn = p["api.bluez5.connection"]
    if conn ~= "connected" then
      log:info ("sparephone-bluez-activate: the phone's device is " .. tostring (conn) ..
                "; activating it anyway")
      p["api.bluez5.connection"] = "connected"
      event:set_data ("device-properties", p)
    end
  end
}:register ()
