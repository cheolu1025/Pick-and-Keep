"""
AI로 사진 찾기 — 한국어 검색어 ↔ Rekognition 라벨(영어) 사전  (B: 유채민)

사진을 올릴 때 Rekognition이 붙인 라벨(Sea, Dog …)은 photos.labels에 영어로 저장돼 있다.
검색칸에 "바다"를 치면 이 사전으로 Sea·Ocean을 찾고, 그 라벨이 붙은 사진을 보여준다.
영어로 쳐도 찾아지고, 묶음 이름(음식, 자연·풍경 …)으로 쳐도 그 묶음 사진이 나온다.

- KO: 한국어 이름 → 영어 라벨들. 한 사진에 여러 이름이 붙을 수 있다.
- 분류(classify.py)에서 쓰는 라벨은 모두 들어 있고, 사진에 자주 붙는 라벨을 더 넣었다.
"""

KO: dict[str, list[str]] = {
    # 사람
    "사람": ["Person", "People", "Human", "Adult", "Man", "Woman", "Boy", "Girl", "Child", "Baby"],
    "얼굴": ["Face", "Head", "Portrait", "Selfie"],
    "셀카": ["Selfie"], "인물 사진": ["Portrait"],
    "아기": ["Baby", "Newborn", "Toddler"], "아이": ["Child", "Kid", "Boy", "Girl", "Baby"],
    "남자": ["Man", "Male", "Boy"], "여자": ["Woman", "Female", "Girl"],
    "미소": ["Smile", "Happy", "Laughing"], "단체 사진": ["People", "Crowd", "Group"],
    # 동물
    "동물": ["Animal", "Mammal", "Pet", "Wildlife", "Livestock"],
    "반려동물": ["Pet", "Dog", "Puppy", "Cat", "Kitten"],
    "강아지": ["Dog", "Puppy", "Canine"], "개": ["Dog", "Puppy", "Canine"],
    "고양이": ["Cat", "Kitten"], "새": ["Bird"], "말": ["Horse"], "소": ["Cow", "Cattle"],
    "양": ["Sheep"], "물고기": ["Fish"], "토끼": ["Rabbit"], "햄스터": ["Hamster", "Rodent"],
    "오리": ["Duck"], "곤충": ["Insect", "Butterfly", "Bee"], "나비": ["Butterfly"],
    "파충류": ["Reptile", "Lizard", "Turtle", "Snake"], "거북": ["Turtle"],
    # 음식
    "음식": ["Food", "Meal", "Dish", "Lunch", "Dinner", "Breakfast"],
    "아침": ["Breakfast"], "점심": ["Lunch"], "저녁": ["Dinner"],
    "치킨": ["Fried Chicken"], "피자": ["Pizza"], "햄버거": ["Burger", "Hamburger"],
    "면": ["Noodle", "Pasta", "Ramen"], "라면": ["Noodle", "Ramen"], "파스타": ["Pasta", "Spaghetti"],
    "초밥": ["Sushi"], "해산물": ["Seafood", "Shrimp", "Crab"], "케이크": ["Cake"],
    "디저트": ["Dessert", "Sweets", "Cake", "Ice Cream", "Cookie"], "과자": ["Sweets", "Cookie", "Snack"],
    "아이스크림": ["Ice Cream"], "빵": ["Bread", "Bakery"], "과일": ["Fruit"],
    "커피": ["Coffee", "Latte", "Espresso"], "음료": ["Beverage", "Drink", "Juice"],
    "술": ["Alcohol", "Beer", "Wine", "Cocktail"], "맥주": ["Beer"], "와인": ["Wine"],
    "칵테일": ["Cocktail"], "주스": ["Juice"], "고기": ["Meat", "Steak", "Pork", "Beef"],
    # 자연·풍경
    "자연": ["Nature", "Outdoors", "Landscape", "Scenery"], "풍경": ["Landscape", "Scenery", "Nature"],
    "바다": ["Sea", "Ocean", "Shoreline", "Coast", "Waterfront"], "해변": ["Beach", "Coast", "Shoreline", "Sand"],
    "모래": ["Sand"], "파도": ["Wave", "Sea"], "호수": ["Lake"], "강": ["River"], "물": ["Water"],
    "산": ["Mountain", "Peak", "Mountain Range", "Hill"], "숲": ["Forest", "Woodland", "Grove"],
    "나무": ["Tree", "Plant"], "공원": ["Park"], "정원": ["Garden"], "들판": ["Field", "Grass"],
    "잔디": ["Grass", "Lawn"], "식물": ["Plant", "Vegetation", "Potted Plant"],
    "꽃": ["Flower", "Blossom", "Cherry Blossom", "Rose"], "벚꽃": ["Cherry Blossom"], "장미": ["Rose"],
    "하늘": ["Sky", "Outdoors"], "구름": ["Cloud", "Cumulus"], "노을": ["Sunset", "Dusk", "Sunrise"],
    "일출": ["Sunrise", "Dawn"], "해": ["Sun", "Sunlight", "Sunset", "Sunrise"], "달": ["Moon"],
    "밤": ["Night", "Night Sky"], "별": ["Star", "Night Sky"], "눈": ["Snow", "Winter"],
    "겨울": ["Winter", "Snow"], "가을": ["Autumn", "Maple"], "단풍": ["Maple", "Autumn"],
    "섬": ["Island"], "폭포": ["Waterfall"], "바위": ["Rock"],
    # 도시·건물
    "도시": ["City", "Urban", "Metropolis", "Cityscape", "Downtown"], "야경": ["Cityscape", "Night", "City"],
    "건물": ["Building", "Architecture", "Office Building", "High Rise", "Skyscraper"],
    "빌딩": ["Skyscraper", "High Rise", "Office Building"], "탑": ["Tower", "Spire"],
    "다리": ["Bridge"], "거리": ["Street", "Road", "Alley"], "길": ["Road", "Street", "Path"],
    "동네": ["Neighborhood", "Town"], "자동차": ["Car", "Vehicle"], "차": ["Car", "Vehicle"],
    "버스": ["Bus"], "기차": ["Train"], "자전거": ["Bicycle"], "배": ["Boat", "Ship", "Sailboat"],
    "비행기": ["Airplane", "Aircraft"],
    # 실내·장소
    "실내": ["Indoors", "Room", "Interior Design"], "카페": ["Cafe", "Coffee Shop"],
    "식당": ["Restaurant", "Cafeteria", "Dining Room"], "가게": ["Shop", "Store"], "시장": ["Market"],
    "마트": ["Supermarket"], "쇼핑몰": ["Mall"], "빵집": ["Bakery"], "극장": ["Theater"],
    "공연": ["Concert", "Stage", "Theater"], "공항": ["Airport", "Terminal"],
    "역": ["Train Station", "Subway", "Terminal"], "지하철": ["Subway"],
    "거실": ["Living Room"], "침실": ["Bedroom", "Bed"], "부엌": ["Kitchen"], "방": ["Room"],
    "가구": ["Furniture", "Chair", "Table", "Sofa"], "인테리어": ["Interior Design", "Home Decor"],
    # 물건
    "물건": ["Figurine", "Toy"], "장난감": ["Toy", "Lego", "Doll", "Teddy Bear", "Plush"],
    "인형": ["Doll", "Teddy Bear", "Plush", "Figurine"], "피규어": ["Figurine"], "레고": ["Lego"],
    "화장품": ["Cosmetics", "Lipstick", "Perfume"], "향수": ["Perfume"], "립스틱": ["Lipstick"],
    "병": ["Bottle"], "가방": ["Bag", "Handbag", "Backpack"], "지갑": ["Wallet"],
    "액세서리": ["Jewelry", "Necklace", "Ring", "Accessories"], "목걸이": ["Necklace"], "반지": ["Ring"],
    "시계": ["Watch", "Wristwatch", "Clock"], "안경": ["Glasses", "Sunglasses"],
    "모자": ["Hat", "Cap"], "옷": ["Clothing", "Shirt", "T-Shirt", "Coat", "Jacket", "Dress"],
    "신발": ["Shoe", "Sneaker", "Footwear"], "휴대폰": ["Phone", "Mobile Phone"],
    "카메라": ["Camera"], "헤드폰": ["Headphones"], "키보드": ["Keyboard"],
    "컴퓨터": ["Computer", "Laptop", "Monitor"], "책": ["Book"], "펜": ["Pen"],
    "카드": ["Credit Card"], "컵": ["Cup", "Mug"], "그릇": ["Bowl", "Cookware", "Plate"],
    "그림": ["Painting", "Art", "Drawing"], "포스터": ["Poster"],
    # 글자·화면 사진
    "문서": ["Document", "Text", "Page", "Paper", "File", "Letter"], "글자": ["Text"],
    "영수증": ["Receipt"], "메뉴판": ["Menu"], "스크린샷": ["Screenshot", "Webpage"],
    "표": ["Chart", "Diagram", "Plot"], "그래프": ["Chart", "Plot", "Diagram"],
}

# 라벨 하나에 이름이 여러 개면 화면에는 그 라벨이 맨 앞에 있는 이름을 쓴다
# (Dog → '반려동물'이 아니라 '강아지', Sea → '파도'가 아니라 '바다')
EN_TO_KO: dict[str, str] = {}
for _ko, _labels in KO.items():
    EN_TO_KO.setdefault(_labels[0].lower(), _ko)
for _ko, _labels in KO.items():
    for _en in _labels:
        EN_TO_KO.setdefault(_en.lower(), _ko)


def normalize(q: str) -> str:
    return " ".join((q or "").strip().split()).lower()


def labels_for(q: str) -> set[str]:
    """검색어 → 찾아볼 영어 라벨(소문자). 사전에 있는 말이면 그 라벨들, 영어는 그대로."""
    q = normalize(q)
    if not q:
        return set()
    out = {q}                                    # 영어로 친 경우 (sea, dog)
    if q in KO:                                  # 사전에 그대로 있는 말 (바다, 꽃)
        out.update(l.lower() for l in KO[q])
    elif len(q) >= 2:                            # 없으면 그 말이 들어간 이름 (인형 → 인형, '단체' → 단체 사진)
        for ko, labels in KO.items():            # 한 글자는 '강'→강아지처럼 엉뚱하게 걸려서 하지 않는다
            if q in ko:
                out.update(l.lower() for l in labels)
    return out


def ko_name(label: str) -> str:
    """라벨 이름을 한국어로 (사전에 없으면 영어 그대로)"""
    return EN_TO_KO.get((label or "").lower(), label)
