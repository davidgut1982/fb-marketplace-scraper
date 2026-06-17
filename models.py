"""Models and Constants"""

from enum import Enum

LOGIN_URL = "https://www.facebook.com/login/device-based/regular/login/"

# Params: City, Category, Query
# Set City as "category" for generic (no city)
# Set Category as "search" for any
# Example Query: "query=iphone&sortBy=creation_time_descend"
MARKETPLACE_URL = "https://www.facebook.com/marketplace/{0}/{1}?{2}"

CATEGORIES_URL = "https://www.facebook.com/marketplace/categories"

# For URL: replace(" ", "").lower()
CATEGORIES = [
    "Search",
    "Vehicles",
    "Apparel",
    "Classifieds",
    "Electronics",
    "Entertainment",
    "Family",
    "Free",
    "Garden",
    "Hobbies",
    "Home",
    "Home-Improvements",
    "Property Rentals",
    "Property For Sale",
    "Instruments",
    "Office-Supplies",
    "Pets",
    "Sports",
    "Toys",
    "Test"
]

SORT = {
    "None": None,
    "Price: Lowset first":"price_ascend",
    "Price: Highest first": "price_descend",
    "Date listed: Newest first": "creation_time_descend",
    "Date listed: Oldest first": "creation_time_ascend",
    "Distance: Nearest first": "distance_ascend",
    "Distance: Farthest first": "distance_descend",
    "Mileage: Lowest first": "vehicle_mileage_ascend",
    "Mileage: Highest first": "vehicle_mileage_descend",
    "Year: Newest": "vehicle_year_descend",
    "Year: Oldest": "vehicle_year_ascend"
    }

# For URL: replace(" ", "_").lower()
CONDITION = [
    "New",
    "Used Like New",
    "Used Good",
    "Used Fair"
]

# ---------------------------------------------------------------------------
# Car-marketplace category routing.
#
# A query's `source_category` (set in queries.yaml, e.g. "cta") selects the
# correct vehicle section per source WITHOUT changing the DealFinder scoring
# `category`, which stays overloaded across FB / Craigslist / OfferUp and is the
# join key into search_criteria for the scorer.
# ---------------------------------------------------------------------------

# Craigslist URL section codes. "cta" = cars+trucks (by owner+dealer).
CRAIGSLIST_CATEGORY_MAP = {
    "search":      "sss",   # all for sale (default, non-car)
    "tires":       "wta",   # wheels + tires
    "electronics": "sys",   # computers / electronics
    "bikes":       "bik",   # bikes
    "sports":      "spo",   # sporting goods (rowing machines, etc.)
    "cta":         "cta",   # cars + trucks (vehicle queries)
    "vehicles":    "cta",   # alias so one source_category works for FB + CL
    "cars":        "cta",
}

# Facebook Marketplace URL category section for vehicle queries. The FB URL is
# https://www.facebook.com/marketplace/{city}/{category}?{params}; "vehicles"
# is FB's dedicated cars section (exposes year/mileage filters + vehicle sorts).
VEHICLE_SOURCE_CATEGORIES = {
    "cta":      "vehicles",
    "vehicles": "vehicles",
    "cars":     "vehicles",
}

# FB Marketplace vehicle filter param names (used when building the vehicles
# query string). These complement the vehicle sort constants already in SORT.
FB_VEHICLE_PARAMS = {
    "min_year":     "minYear",
    "max_year":     "maxYear",
    "max_mileage":  "maxMileage",
}

class FBClassBullshit(Enum):
    """Where to find these elements in the HTML"""

    IMAGE = "xt7dq6l xl1xv1r x6ikm8r x10wlt62 xh8yej3"
    LISTINGS = (
        "x9f619 x78zum5 x1r8uery xdt5ytf x1iyjqo2 xs83m0k x135b78x x11lfxj5 "
        "xexx8yu x18d9i69 xnpuxes x1cjf5ee x17dddeq"
    )
    TITLE = "x1lliihq x6ikm8r x10wlt62 x1n2onr6"
    PRICE = (
        "x193iq5w xeuugli x13faqbe x1vvkbs x1xmvt09 x1lliihq x1s928wv xhkezso x1gmr53x "
        "x1cpjm7i x1fgarty x1943h6x xudqn12 x676frb x1lkfr7t x1lbecb7 x1s688f xzsf02u"
    )
    URL = (
        "x1i10hfl xjbqb8w x1ejq31n xd10rxx x1sy0etr x17r0tee x972fbf xcfux6l x1qhh985 "
        "xm0m39n x9f619 x1ypdohk xt0psk2 xe8uvvx xdj266r x11i5rnm xat24cr x1mh8g0r "
        "xexx8yu x4uap5 x18d9i69 xkhd6sd x16tdsg8 x1hl2dhg xggy1nq x1a2a7pz x1heor9g "
        "x1sur9pj xkrqix3 x1lku1pv"
    )
    LOCATION = "x1lliihq x6ikm8r x10wlt62 x1n2onr6 xlyipyv xuxw1ft x1j85h84"
