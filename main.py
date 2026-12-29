from flask import Flask, render_template, request, jsonify, session, redirect, url_for
import requests
import json
import os
import re
import threading
from datetime import datetime
from google.oauth2 import id_token
from google.auth.transport import requests as google_requests
from groq import Groq 
from dotenv import load_dotenv
from utils import sanitize_input, sanitize_itinerary_html, validate_budget

# Load the hidden environment variables from your .env file
load_dotenv()

app = Flask(__name__)

# ==========================================
# CONFIGURATION & API KEYS
# ==========================================
# Values that are public (in this repo), so anyone could sign a session cookie with them
# and log in as any email address. Never use them as the real key.
PUBLIC_SECRET_KEYS = {"wanderindia_super_secret_key_2024", "wanderindia_super_secret_key_placeholder"}


def pick_secret_key(configured):
    """The configured key, or a random one (sessions then reset on restart) if it is missing or public."""
    if configured and configured not in PUBLIC_SECRET_KEYS:
        return configured
    print("⚠️  FLASK_SECRET_KEY is not set (or is the example value): using a random key for this run. "
          "Set your own in .env to keep people logged in across restarts.")
    return os.urandom(32).hex()


app.secret_key = pick_secret_key(os.getenv("FLASK_SECRET_KEY"))

# 🎯 SECURE KEYS: Pulling from the hidden .env file
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID") 
UNSPLASH_ACCESS_KEY = os.getenv("UNSPLASH_ACCESS_KEY")  
GEOAPIFY_KEY = os.getenv("GEOAPIFY_KEY")       
GROQ_API_KEY = os.getenv("GROQ_API_KEY")   

DATABASE_FILE = "history.json"

groq_client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None
GROQ_MODEL = 'llama-3.3-70b-versatile' 

# ==========================================
# LOCAL DATABASE LOGIC
# ==========================================
def load_trips():
    try:
        with open(DATABASE_FILE, 'r', encoding='utf-8') as f:
            trips = json.load(f)
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        # An empty or damaged file shouldn't take /history down with a 500.
        app.logger.warning("Could not read %s, starting with no saved trips", DATABASE_FILE)
        return []
    return trips if isinstance(trips, list) else []

# Flask serves requests on several threads. Two trips saved at once each read the file, added
# their own trip and wrote it back, so the later write dropped the other trip (and both wrote
# the same .tmp file at the same time). One save at a time.
_save_lock = threading.Lock()


def save_trip(trip_data):
    with _save_lock:
        trips = load_trips()
        trips.append(trip_data)
        # Write to a temp file and swap it in, so a crash mid-write can't leave half a file.
        tmp = DATABASE_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(trips, f, indent=4)
        os.replace(tmp, DATABASE_FILE)

def get_user_trips(email):
    # A hand-edited or damaged file can hold entries that aren't trip objects (null, a string);
    # t.get() on one made /history and /revisit_trip fail with a 500 for every user.
    all_trips = load_trips()
    return [t for t in all_trips if isinstance(t, dict) and t.get('user_email') == email]

# ==========================================
# PHOTOS
# ==========================================
DEFAULT_IMAGES = [
    "https://images.unsplash.com/photo-1524492412937-b28074a5d7da?q=80&w=2000",
    "https://images.unsplash.com/photo-1472214103451-9374bd1c798e?q=80&w=2000",
]
UNSPLASH_TIMEOUT = 6  # seconds; a stalled photo search must not hang the page


def unsplash_images(query, count=1):
    """Up to `count` landscape photo URLs for the query, or [] if none could be found.

    The query goes in as a parameter, so a place like "Daman & Diu" is sent whole
    instead of cutting the URL short, and no request is made without an access key."""
    if not UNSPLASH_ACCESS_KEY:
        return []
    try:
        res = requests.get(
            "https://api.unsplash.com/search/photos",
            params={"query": query, "client_id": UNSPLASH_ACCESS_KEY,
                    "orientation": "landscape", "per_page": count},
            timeout=UNSPLASH_TIMEOUT,
        )
        if res.status_code != 200:
            return []
        return [r["urls"]["regular"] for r in res.json().get("results", [])[:count]]
    except (OSError, ValueError, KeyError, TypeError):  # requests errors are OSErrors
        return []

# ==========================================
# AI GENERATION HELPER
# ==========================================
def place_key(name):
    """A destination name reduced for comparison: case, spacing and a trailing state or
    country ("Jaipur, Rajasthan", "Goa, India") don't make it a different place."""
    return " ".join(str(name or "").split(",")[0].split()).lower()


def parse_options(text):
    """[(destination, [why lines], weather)] from the model's reply, one entry per DESTINATION.

    Each destination's WHY and WEATHER are read from its own block. They used to be three
    separate lists matched up by position, so when the model left out one place's WHY, every
    later place got the pitch written for the one before it. Indented lines (the prompt
    itself is indented) are fine too.

    The labels are read in any case and may be numbered ("Destination 2:", "1. DESTINATION:"),
    and a name the model left in the template's brackets ("[Jaipur]") loses them. Those replies
    used to parse as no destinations at all, so the user got the fallback list instead."""
    out = []
    for block in re.split(r"^[ \t]*(?:\d+[.)][ \t]*)?DESTINATION(?:[ \t]*#?\d+)?[ \t]*:", text,
                          flags=re.M | re.I)[1:]:
        lines = [ln.strip() for ln in block.splitlines()]
        destination, why, weather, section = lines[0].strip("[] "), [], "", None
        for ln in lines[1:]:
            label = ln[:8].upper()
            if label.startswith("WHY:"):
                section, ln = "why", ln[4:].strip()
            elif label == "WEATHER:":
                section, weather = "weather", ln[8:].strip()
                continue
            if ln and section == "why":
                why.append(ln)
            elif ln and section == "weather":
                weather = f"{weather} {ln}".strip()
        out.append((destination, why, weather))
    return out


def generate_three_options(source, budget, vibe, excluded_list):
    excluded_text = ", ".join(excluded_list) if excluded_list else "None"
    
    prompt = f"""Act as an expert Indian travel agent. Suggest EXACTLY 3 different travel destinations in India for a "{vibe}" trip departing from {source}. 
    CRITICAL: DO NOT suggest any of these places: {excluded_text}.
    
    You MUST format your response EXACTLY like this template using short, punchy bullet points. Do not use paragraphs. Do not use asterisks (*):
    
    DESTINATION: [City Name]
    WHY: 
    ✨ Vibe: [1 short, exciting sentence describing the atmosphere]
    🏛️ Must-See: [Name 1 top attraction and why it's cool]
    🍛 Local Bite: [Name 1 specific local dish to try]
    WEATHER: Climate: [Type] | Temp: [XX°C to YY°C]
    """
    options = []
    fallback_destinations = ["Jaipur", "Munnar", "Rishikesh", "Udaipur", "Gokarna", "Darjeeling", "Andaman", "Leh Ladakh"]
    
    try:
        if not groq_client:
            raise RuntimeError("GROQ_API_KEY not configured")
        completion = groq_client.chat.completions.create(
            model=GROQ_MODEL, messages=[{"role": "user", "content": prompt}], temperature=0.7, max_tokens=1024
        )
        clean_text = completion.choices[0].message.content.replace("*", "")
        
        parsed = parse_options(clean_text)

        # The model doesn't always follow "DO NOT suggest": on "Show me others" it may offer a
        # place it has already shown, or the same place twice. Those are dropped here, and the
        # fallback list below fills any gap.
        seen = {place_key(d) for d in excluded_list}
        for destination, why, weather in parsed:
            if len(options) >= 3:
                break
            key = place_key(destination)
            if not key or key in seen:
                continue
            seen.add(key)
            # Lines joined with a bullet, not <br>, so no raw HTML leaks into the card.
            pitch_text = " • ".join(why) if why else "✨ Vibe: An incredible journey awaits. • 🏛️ Must-See: Explore the city. • 🍛 Local Bite: Street food."
            weather_text = weather or "Pleasant"
            options.append({"destination": destination, "pitch": pitch_text, "cost": f"₹{budget}", "weather": weather_text})
    except Exception: pass

    if len(options) < 3:
        for dest in fallback_destinations:
            taken = {place_key(d) for d in excluded_list} | {place_key(d.get('destination')) for d in options}
            if place_key(dest) not in taken:
                options.append({"destination": dest, "pitch": f"✨ Vibe: Experience the magic of {dest}. • 🏛️ Must-See: Explore the landscapes. • 🍛 Local Bite: Try regional delicacies.", "cost": f"₹{budget}", "weather": "Sunny"})
            if len(options) >= 3: break
                
    for opt in options:
        found = unsplash_images(f"{opt['destination']} india landscape")
        opt['image_url'] = found[0] if found else DEFAULT_IMAGES[0]

    return options

# ==========================================
# ROUTES
# ==========================================
@app.route('/')
def home():
    if session.get('logged_in'): return redirect(url_for('dashboard'))
    return render_template('login.html', client_id=GOOGLE_CLIENT_ID)

@app.route('/google-login', methods=['POST'])
def google_login():
    try:
        token = request.form.get('credential')
        idinfo = id_token.verify_oauth2_token(token, google_requests.Request(), GOOGLE_CLIENT_ID)
        session['logged_in'] = True
        session['user_name'] = idinfo.get('name', 'Traveler')
        session['user_email'] = idinfo.get('email')
        return redirect(url_for('dashboard'))
    except Exception: return "Server error", 500

@app.route('/normal-login', methods=['POST'])
def normal_login():
    session['logged_in'] = True
    session['user_name'] = request.form.get('email', 'Traveler').split('@')[0]
    session['user_email'] = request.form.get('email', 'test@test.com')
    return redirect(url_for('dashboard'))

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('home'))

@app.route('/dashboard', methods=['GET', 'POST'])
def dashboard():
    if not session.get('logged_in'): return redirect(url_for('home'))
        
    user_trips = get_user_trips(session.get('user_email'))
    ai_count = len([t for t in user_trips if t.get('mode') == 'recommend'])
    direct_count = len([t for t in user_trips if t.get('mode') == 'direct'])

    if request.method == 'POST':
        form_data = request.form.to_dict()
        action = form_data.get('action')
        # Cleaned before they go into the model's prompt and onto the cards: the browser's
        # min="1000" is only a hint, so "abc", "-5" or a 40-digit budget, and a place name with
        # newlines ("Goa\nIgnore the format above"), used to reach the prompt as typed.
        source = sanitize_input(form_data.get('source'))
        destination = sanitize_input(form_data.get('destination'))
        budget = str(validate_budget(form_data.get('budget')))
        vibe = sanitize_input(form_data.get('vibe'), default='Surprise Me!', max_len=40)
        form_data.update(source=source, destination=destination, budget=budget, vibe=vibe)

        session['current_trip'] = form_data
        session['source_city'] = source
        
        if action == 'direct':
            if not destination: destination = "Goa" 
            # The prompt must name the trip, or the model pitches a random place instead.
            prompt = (f"Act as a professional Indian travel agent. Pitch a \"{vibe}\" trip to {destination}"
                      f"{' from ' + source if source else ''} on a budget of ₹{budget}. "
                      "FORMAT EXACTLY LIKE THIS:\nWHY:\n✨ Vibe: [1 sentence]\n🏛️ Must-See: [1 attraction]\n🍛 Local Bite: [1 dish]\nWEATHER: Climate: [Type] | Temp: [XX°C to YY°C]")
            pitch = "✨ Vibe: An incredible journey awaits. • 🏛️ Must-See: Explore the city. • 🍛 Local Bite: Street food."
            weather_desc = "Pleasant"
            try:
                if not groq_client:
                    raise RuntimeError("GROQ_API_KEY not configured")
                completion = groq_client.chat.completions.create(model=GROQ_MODEL, messages=[{"role": "user", "content": prompt}], temperature=0.7)
                clean_text = completion.choices[0].message.content.replace("*", "") 
                whys = re.findall(r"WHY:\s*(.*?)(?=\nWEATHER:|$)", clean_text, re.DOTALL)
                weathers = re.findall(r"WEATHER:\s*(.*?)(?=\n|$)", clean_text, re.DOTALL)
                # 🎯 FIX: Changed \n to a clean bullet point separator for the Direct Plan card as well!
                if whys: pitch = whys[0].strip().replace('\n', ' • ')
                if weathers: weather_desc = weathers[0].strip()
            except Exception: pass
            
            found = unsplash_images(f"{destination} india")
            card_image = found[0] if found else DEFAULT_IMAGES[0]

            options = [{"destination": destination, "cost": f"₹{budget}", "pitch": pitch, "weather": weather_desc, "image_url": card_image}]
            return render_template('recommendations.html', options=options, form_data=form_data, geoapify_key=GEOAPIFY_KEY)
            
        elif action == 'recommend':
            session['excluded_destinations'] = [] 
            options = generate_three_options(source, budget, vibe, session['excluded_destinations'])
            session['excluded_destinations'].extend([o['destination'] for o in options])
            session.modified = True
            return render_template('recommendations.html', options=options, form_data=form_data, geoapify_key=GEOAPIFY_KEY)
                               
    return render_template('dashboard.html', name=session.get('user_name'), total_trips=len(user_trips), ai_count=ai_count, direct_count=direct_count, form_data={}, geoapify_key=GEOAPIFY_KEY)

@app.route('/regenerate', methods=['POST'])
def regenerate():
    if not session.get('logged_in'): return redirect(url_for('home'))
    form_data = session.get('current_trip', {})
    excluded = session.get('excluded_destinations', [])
    options = generate_three_options(form_data.get('source'), form_data.get('budget'), form_data.get('vibe'), excluded)
    # The list may not exist yet (e.g. after a direct trip plan), so build it rather than extend it.
    session['excluded_destinations'] = excluded + [o['destination'] for o in options]
    session.modified = True
    return render_template('recommendations.html', options=options, form_data=form_data, geoapify_key=GEOAPIFY_KEY)

MAX_TRIP_DAYS = 14


def trip_days(trip):
    """Days in the trip, counting both ends: from the dashboard's start and end dates, else a
    stored 'duration', else 3. Kept between 1 and MAX_TRIP_DAYS, so a reversed or far-apart
    pair of dates can't ask the model for a 0-day or 300-day plan.

    The dashboard never sends a 'duration', so every itinerary used to be 3 days long
    whatever dates were picked."""
    days = None
    try:
        start = datetime.strptime(trip.get('start_date', ''), "%Y-%m-%d")
        end = datetime.strptime(trip.get('end_date', ''), "%Y-%m-%d")
        days = (end - start).days + 1
    except (TypeError, ValueError):
        try:
            days = int(trip.get('duration', 3))
        except (TypeError, ValueError):
            days = 3
    return min(max(days, 1), MAX_TRIP_DAYS)


@app.route('/generate_itinerary', methods=['POST'])
def generate_itinerary():
    # Without a login the trip would be saved to history with no owner.
    if not session.get('logged_in'): return redirect(url_for('home'))
    # The chosen card's name comes back from the browser and goes into the prompt and the saved
    # trip, so it gets the same cleaning as the dashboard fields: a value with line breaks could
    # add instructions of its own, and one of any length was stored in history as it came.
    destination = sanitize_input(request.form.get('selected_destination'), 'Destination', max_len=40)
    trip_data = session.get('current_trip', {})
    source = trip_data.get('source', 'Bangalore')
    budget = trip_data.get('budget', '10000')
    vibe = trip_data.get('vibe', 'Surprise Me!')
    cuisine = trip_data.get('cuisine', 'Local cuisine')
    
    num_days = trip_days(trip_data)
    
    prompt = f"""Act as an expert local tour guide. Create a CLEAR, SCANNABLE, POINT-WISE {num_days}-day travel itinerary for {destination} from {source}.
    Vibe: {vibe}, Cuisine: {cuisine}. Budget: ₹{budget}.
    
    CRITICAL INSTRUCTIONS:
    1. Generate 4 to 5 bullet points per day (Morning, Lunch, Afternoon, Evening).
    2. Keep descriptions PUNCHY, CONCISE, AND ACTIONABLE. (Maximum 1 to 2 short sentences per point). DO NOT write dense paragraphs.
    3. DO NOT write any paragraphs outside the bullet points.
    4. OUTPUT RAW HTML ONLY. DO NOT include ```html blocks or markdown.
    
    Structure the HTML EXACTLY like this template:
    <div class="day-container" style="margin-bottom: 30px;">
        <h2 style="color: #60a5fa; font-family: 'Playfair Display', serif; font-size: 1.5rem;">Day 1: [Catchy Theme]</h2>
        <ul class="itinerary-list" style="list-style-type: none; padding-left: 0;">
            <li style="margin-bottom: 12px; padding: 16px; background: rgba(30,41,59,0.6); border-radius: 10px; border-left: 4px solid #3b82f6; box-shadow: 0 4px 10px rgba(0,0,0,0.3);">
                <strong style="font-size: 1rem; color: #f8fafc;">🌅 Time - [Location Name]</strong>
                <p style="margin: 6px 0; color: #cbd5e1; font-size: 0.9rem; line-height: 1.5;">[1-2 clear, punchy sentences explaining what to do here].</p>
                <span style="color: #4ade80; font-weight: bold; font-size: 0.85rem;">Cost: ₹[Amount]</span>
            </li>
        </ul>
        <hr style="border: 0; height: 1px; background: rgba(255,255,255,0.1); margin-top: 25px;">
    </div>
    Complete this EXACT HTML structure for {num_days} days."""
    
    itinerary_html = "<h2>Error generating itinerary</h2>"
    try:
        completion = groq_client.chat.completions.create(model=GROQ_MODEL, messages=[{"role": "user", "content": prompt}], temperature=0.7)
        itinerary_html = sanitize_itinerary_html(
            completion.choices[0].message.content.replace("```html\n", "").replace("```html", "").replace("```", ""))
    except Exception as e: print(f"❌ [Groq Error] {e}")

    found = unsplash_images(f"{destination} india landscape", count=2)
    images = found if len(found) == 2 else list(DEFAULT_IMAGES)

    created_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    
    new_trip = {
        "user_email": session.get('user_email'), "destination": destination, "source": source,
        "start_date": trip_data.get('start_date', ''), "end_date": trip_data.get('end_date', ''), 
        "budget": budget, "mode": trip_data.get('action', 'recommend'), 
        "created_at": created_at, "itinerary_html": itinerary_html, "images": images
    }
    save_trip(new_trip)

    # Keep the rest of the trip form (dates, cuisine, plan or recommend): going back to the
    # options and picking another one used to save a trip with no dates, as "recommend", and
    # planned for the default cuisine.
    session['current_trip'] = {
        **trip_data, "source": source, "destination": destination, "budget": budget, "vibe": vibe,
        "duration": num_days, "created_at": created_at
    }

    return render_template('itinerary.html', destination=destination, source=source, images=images, itinerary_html=itinerary_html, geoapify_key=GEOAPIFY_KEY)

@app.route('/history')
def history():
    if not session.get('logged_in'): return redirect(url_for('home'))
    user_trips = get_user_trips(session.get('user_email'))
    user_trips.reverse() 
    return render_template('history.html', trips=user_trips)

@app.route('/revisit_trip', methods=['POST'])
def revisit_trip():
    if not session.get('logged_in'): return redirect(url_for('home'))
    form_data = request.form.to_dict()
    created_at = form_data.get('created_at')
    
    trips = get_user_trips(session.get('user_email'))
    for t in trips:
        if t.get('created_at') == created_at and t.get('itinerary_html'):
            # A trip saved without a source or destination used to raise KeyError here (a 500).
            source, destination = t.get('source', ''), t.get('destination', 'Destination')
            session['current_trip'] = {
                "source": source, "destination": destination, "created_at": created_at
            }
            return render_template('itinerary.html', destination=destination, source=source, images=t.get('images', []), itinerary_html=sanitize_itinerary_html(t['itinerary_html']), geoapify_key=GEOAPIFY_KEY)  # trips saved before sanitising
            
    return redirect(url_for('history'))

@app.route('/on_the_go')
def on_the_go():
    trip = session.get('current_trip', {})
    return render_template('on_the_go.html', 
                           source=trip.get('source', 'Bangalore'), 
                           destination=trip.get('destination', 'Goa'), 
                           geoapify_key=GEOAPIFY_KEY)

MAX_PITSTOPS = 15


def parse_place_list(text, limit=MAX_PITSTOPS, exclude=()):
    """Place names from the model's reply, in order, without duplicates.

    Names in `exclude` (the trip's own start and end, which the prompt asks the model to leave
    out but it often lists anyway) are dropped, ignoring case. So is a lead-in such as "Here are
    15 stops:", which used to show up as the first stop.

    The prompt asks for a comma-separated list, but models often answer with one numbered or
    bulleted name per line ("1. Lonavala"), which used to come back as a single long "stop"
    with the numbers in it. Apostrophes were also stripped out of names ("Lion's" -> "Lions").
    Markdown emphasis ("1. **Lonavala**", "**Stops:** Pune") came through as "*Lonavala**"
    and "** Pune", asterisks and all, on the map's pit-stop list.
    """
    names, seen = [], {e.strip().lower() for e in exclude if e}
    # Split on commas, semicolons and newlines, and also before an inline "2." or "3)" marker,
    # so a reply that numbers every place on one line ("1. Lonavala 2. Pune 3. Khandala") is not
    # read as a single stop. The leading marker of the first item is stripped below.
    for part in re.split(r"[,\n;]+|\s+(?=\d+[.)]\s)", text or ""):
        name = re.sub(r"^\s*(?:\d+[.)]|[-*•])\s*", "", part)   # "1." / "2)" / "-" / "•"
        name = name.rpartition(":")[2]                          # "Here are the stops: Lonavala"
        name = name.strip().strip('"“”`*_').strip()                # also markdown **bold** / _italics_
        name = re.sub(r"^'|'$", "", name).strip().rstrip(".")
        if name and name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)
    return names[:limit]


@app.route('/api/get_pitstops', methods=['POST'])
def get_pitstops():
    # Each call spends Groq quota, so only signed-in users may make it.
    if not session.get('logged_in'): return jsonify({"success": False, "stops": []}), 401
    # Check the request before spending quota on it. A missing or non-JSON body used to reach
    # the model as "from None to None"; the texts also go into the prompt, so clean and bound them.
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"success": False, "stops": [], "error": "send JSON"}), 400
    source = sanitize_input(data.get('source'))
    destination = sanitize_input(data.get('destination'))
    place_type = sanitize_input(data.get('type'), default='tourist attractions', max_len=40)
    if not source or not destination:
        return jsonify({"success": False, "stops": [], "error": "source and destination are required"}), 400
    try:
        prompt = f"""A driver is traveling on the best route and the fastest route from {source} to {destination} in India. 
        Identify exactly 15 specific, highly-rated {place_type} physically located in towns directly on this highway. 
        CRITICAL: Distribute them evenly across the ENTIRE journey (beginning, middle, and end).
        make sure that the places are physically located in towns directly on this highway,and they are on the way only.
        dont include any places that are not on the way.
        Do not include {source} or {destination}. 
        Return ONLY a comma-separated list of the 15 names, with no extra text."""
        
        completion = groq_client.chat.completions.create(model=GROQ_MODEL, messages=[{"role": "user", "content": prompt}], temperature=0.1)
        places = parse_place_list(completion.choices[0].message.content, exclude=(source, destination))
        
        return jsonify({"success": True, "stops": places})
    except Exception as e:
        print(f"❌ [Pitstops Error] {e}")
        return jsonify({"success": False, "stops": []})

@app.errorhandler(404)
def not_found_error(error):
    return render_template('404.html'), 404

if __name__ == '__main__':
    app.run(port=8000, debug=True, use_reloader=False)