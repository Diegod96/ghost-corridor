"""Curated Philadelphia corridors: SEPTA bus/trolley routes that run alongside Indego docks.

Stop ids are from SEPTA google_bus.zip v202611220; every stop sits within 300 m of an Indego
station (station_information.json, Haversine).
"""

from app.schemas import CuratedCorridorDef

CURATED_CORRIDORS: tuple[CuratedCorridorDef, ...] = (
    CuratedCorridorDef(
        corridor_id="market-chestnut",
        name="Market / Chestnut & Walnut",
        description="Routes 21 and 42 between 40th St and 2nd St (Chestnut EB / Walnut WB)",
        route_ids=("21", "42"),
        stop_ids=(
            # Chestnut EB
            "421", "598", "622", "623", "21353", "21354", "30634", "21356", "21357", "20976",
            "32637", "6067", "6066", "6065", "6064", "14906", "6062", "6061", "14907", "6060",
            "6115", "6059", "6058", "6057", "14908", "6114", "6113", "6112", "6111", "14909",
            "20970", "20971",
            # Walnut WB
            "433", "21364", "21363", "21362", "21361", "21360", "21359", "19542", "131",
            "14089", "14088", "14086", "14085", "14084", "14081", "14080", "14079", "130",
            "14887", "14886", "14885", "14884", "14883", "14882", "14881", "14880", "20973",
            "20972",
        ),
    ),
    CuratedCorridorDef(
        corridor_id="broad",
        name="Broad Street",
        description="Routes 4 and 16 between Washington Ave and Girard Ave",
        route_ids=("4", "16"),
        # 31123 (299.90 m from its nearest station) is left out to avoid radius-rounding flakes.
        stop_ids=(
            # Southbound
            "143", "17164", "5277", "5144", "17165", "17166", "17167", "17168", "17169",
            "17170", "5131", "15185", "15186", "15187", "15188", "15189", "15190", "15191",
            "15192", "15193", "15194", "15195", "15196", "148",
            # Northbound
            "18273", "5150", "5166", "5152", "5195", "5135", "14996", "5233", "5281", "5318",
            "5229", "15941", "20414", "17261", "17262", "17264", "17265", "17266", "17267",
            "17268", "17269", "17270", "17271", "164",
        ),
    ),
    CuratedCorridorDef(
        corridor_id="girard",
        name="Girard Avenue (G1 / 15)",
        description="Route G1 (former Route 15 trolley) between 33rd St and Berks St",
        route_ids=("G1",),
        stop_ids=(
            # Westbound
            "20986", "20988", "20989", "20991", "342", "20993", "20994", "20995", "20996",
            "20998", "20999", "21001", "21002", "343", "21005", "21006", "21008", "30290",
            "21009", "21010", "21016", "21017", "21018", "21019", "21021", "21022",
            # Eastbound
            "21067", "21068", "21069", "21070", "21071", "21078", "21079", "21080", "21081",
            "21082", "21083", "352", "21086", "21087", "21090", "21091", "21093", "21095",
            "21096", "20978", "21098", "21100", "21101", "21103",
        ),
    ),
    CuratedCorridorDef(
        corridor_id="spruce-pine",
        name="Spruce / Pine / South & Lombard",
        description="Routes 12 and 40 between 40th St and Front St",
        route_ids=("12", "40"),
        stop_ids=(
            # Spruce
            "672", "22128", "22129", "22594", "15229", "15230", "22232", "22573", "30643",
            "22233", "20435", "25097", "22140", "22139", "25095", "673",
            # Pine
            "32128", "32129", "32130", "32131", "32132", "25090", "25091", "25093", "25094",
            "311", "32272", "32273",
            # Lombard
            "30641", "30640", "30639", "30638", "664", "22275", "22274", "22273", "22272",
            "22271", "22270", "22269", "663", "22268", "22267", "22266", "22265", "22264",
            "22263", "22262", "22261", "22260", "22259", "22258", "21249",
            # South
            "30648", "30652", "32440", "32441", "30649", "30644", "30645", "30646", "30647",
            "659", "22239", "22240", "22241", "22242", "22243", "22244", "22245", "660",
            "22246", "22247", "22248", "22249", "22250", "22251", "22252", "22253", "22254",
            "22255", "22256", "22257",
            # Locust
            "25075", "309", "25078", "25082", "25083", "25084", "310", "25085", "25086",
            "25087", "25088", "25089", "25916",
        ),
    ),
)

CURATED_CORRIDORS_BY_ID: dict[str, CuratedCorridorDef] = {
    c.corridor_id: c for c in CURATED_CORRIDORS
}
CURATED_ROUTE_IDS: frozenset[str] = frozenset(r for c in CURATED_CORRIDORS for r in c.route_ids)
CURATED_STOP_IDS: frozenset[str] = frozenset(s for c in CURATED_CORRIDORS for s in c.stop_ids)


def corridors_for_stop(stop_id: str) -> tuple[str, ...]:
    return tuple(c.corridor_id for c in CURATED_CORRIDORS if stop_id in c.stop_ids)


def corridors_for_route(route_id: str) -> tuple[str, ...]:
    return tuple(c.corridor_id for c in CURATED_CORRIDORS if route_id in c.route_ids)
