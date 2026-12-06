
# The tests run the same in anyone's copy: they never read house.json, they use this stand-in owner instead.
from engine import house as _house

_house.use({
    "owner": "Richard",
    "brand": "Crimson Oni",
    "higgsfield_voice": {"id": "test-higgsfield-voice", "name": "Richard-V09"},
    "elevenlabs_voice": {"id": "", "name": "", "model": "eleven_multilingual_v2"},
    "channels": [
        ["Luke Stephens", "@LukeStephensTV", "UCe4_UPAmhz2sqorGbF8oZHA", "796K", "script"],
        ["Legendary Drops", "@LegendaryDrops", "UCPKhwe5ok7BLniu-WWVSrxw", "534K", "script"],
        ["JorRaptor", "@JorRaptor", "UCzF5oxzeidHOZzy4KK5nxCQ", "1.07M", "script"],
        ["The Act Man", "@TheActMan", "UC7WDD6yHgzdqijHluCi1z-Q", "1.97M", "script"],
        ["Moxsy", "@Moxsy", "UCqUYttljh7bvi6mvHzpiMIA", "552K", "script"],
        ["Force Gaming", "@ForceGamingYT", "UCGhs9S33RAeT5DEuKTO4Oew", "1.09M", "script"],
        ["Darth Microtransaction", "@DarthMicrotransaction", "UCAYJSYhkQOiICxDZkzVMl5w", "134K", "script"],
        ["IGN", "@IGN", "UCKy1dAqELo0zrOtPkf0eTMw", "20.1M", "footage"],
    ],
    "cover": {"brush_font": "CrimsonOni-Regular.otf", "accent": "0xE20A18"},
})
