"""Known RU15 artwork from a complete garage capture. Never match by slot or partial name."""

LOCAL_MODELS = {
    "Buckingham SuperVolito S": "supervolitoc.png",
    "Buzzard S": "buzzard2c.png",
    "Dinka Veto Classic": "veto.png",
    "Taco Van": "taco.png",
    "Vapid Bobcat XL": "bobcatxl.png",
    "[RL] Aikawa 240CX": "240sx.png",
    "[RL] Aikawa 370Z": "370z.png",
    "[RL] Alexis LX 570": "lex570.png",
    "[RL] Angelholm Gesko": "jesko20.png",
    "[RL] Appolo Project EV.0": "projectevo.png",
    "[RL] Armand 406": "peugeot406.png",
    "[RL] Attar Motors Sixtean": "sixteen.png",
    "[RL] BJA Snowshark": "snowmobile.png",
    "[RL] Blau & Weiss 3 G20": "bmwg20.png",
    "[RL] Blau & Weiss 5 G60": "5series.png",
    "[RL] Blau & Weiss M4 F82": "m4f82.png",
    "[RL] Blau & Weiss M5 F90 Contention": "m5comp.png",
    "[RL] Blau & Weiss S1000RR": "s1000rr.png",
    "[RL] Blau & Weiss X5 G05": "x5g05.png",
    "[RL] Blau & Weiss X7 G07": "bmwx7.png",
    "[RL] Daimler 190 E": "190e.png",
    "[RL] Daimler 300 SLR": "slr.png",
    "[RL] Daimler C-Class W203": "cclass2.png",
    "[RL] Daimler E-Class W213": "e63s.png",
    "[RL] Daimler G-Class W463": "g55.png",
    "[RL] Daimler G-Class W463 6x6": "g63amg6x6.png",
    "[RL] Daimler G-Class W463 II": "g63.png",
    "[RL] Daimler GLE Coupe C292": "gle63.png",
    "[RL] Daimler Sprynter Br.907": "sprinter.png",
    "[RL] Dale 429": "bell429.png",
    "[RL] Fast Wheels Boner": "hotwheels2.png",
    "[RL] Ferruccio De Silva": "gallardo.png",
    "[RL] Ferruccio Fenumeno": "fenomeno.png",
    "[RL] Ferruccio Hurricane": "huracan.png",
    "[RL] Gerlinger T680": "t680.png",
    "[RL] Haracio Emola": "imola.png",
    "[RL] Horen RS6": "rs6.png",
    "[RL] KMG RC 16": "rc16.png",
    "[RL] Leslie 570-S": "mclaren570s.png",
    "[RL] Millner Benteygo": "bentaygast.png",
    "[RL] Tatsuro GR Superia": "supragr.png",
    "[RL] Tatsuro Land Cruicer 100": "lc100.png",
    "[RL] Tatsuro Land Cruicer 300": "lc300.png",
    "[RL] Wurttem 935": "porsche935.png",
    "[RL] Wurttem Paramena": "panamera17turbo.png",
    "[RL] Yataro Lance Revolution X": "evo10.png",
    "[RL] York Bamford Vulcore": "vulcan.png",
}
_LOCAL_FILES = frozenset(LOCAL_MODELS.values())


def garage_image(model: str, validated_url: str | None) -> str | None:
    # Prefer the collector over an older mapping when the game updates a model.
    filename = validated_url.rsplit("/", 1)[-1] if validated_url else LOCAL_MODELS.get(model)
    if filename in _LOCAL_FILES:
        return f"/garage/vehicles/v1/{filename}"
    return validated_url
