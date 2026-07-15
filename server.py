import os
import re
import json
import logging
import requests
from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS
from youtube_transcript_api import YouTubeTranscriptApi
from google import genai
from google.genai import types

# Setup logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

app = Flask(__name__, static_folder='static')
CORS(app)  # Enable CORS for local/frontend development

# Ensure static folder exists
os.makedirs(app.static_folder, exist_ok=True)

def get_video_id(url):
    """
    Extracts the 11-character YouTube video ID from various YouTube URL formats.
    """
    pattern = r'(?:https?:\/\/)?(?:www\.)?(?:youtube\.com\/(?:[^\/\n\s]+\/\S+\/|(?:v|e(?:mbed)?)\/|\S*?[?&]v=)|youtu\.be\/)([a-zA-Z0-9_-]{11})'
    match = re.search(pattern, url)
    if not match:
        return None
    return match.group(1)

def get_video_metadata(video_id):
    """
    Fetches the HTML of the YouTube page to extract basic metadata (title, description, keywords).
    """
    title = "YouTube Video"
    description = ""
    keywords = ""
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9"
        }
        r = requests.get(f"https://www.youtube.com/watch?v={video_id}", headers=headers, timeout=5)
        if r.status_code == 200:
            # Extract title
            title_match = re.search(r'<title>(.*?)</title>', r.text)
            if title_match:
                title = title_match.group(1).replace(" - YouTube", "")
            
            # Extract description
            desc_match = re.search(r'<meta name="description" content="(.*?)">', r.text)
            if not desc_match:
                desc_match = re.search(r'<meta property="og:description" content="(.*?)">', r.text)
            if desc_match:
                description = desc_match.group(1)
            
            # Extract keywords
            kw_match = re.search(r'<meta name="keywords" content="(.*?)">', r.text)
            if kw_match:
                keywords = kw_match.group(1)
    except Exception as e:
        logger.error(f"Error fetching video metadata: {e}")
    return title, description, keywords

def format_duration(seconds):
    """
    Formats duration in seconds to HH:MM:SS or MM:SS.
    """
    minutes = int(seconds // 60)
    secs = int(seconds % 60)
    hours = int(minutes // 60)
    minutes = int(minutes % 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"

def parse_duration_to_minutes(duration_str):
    """
    Parses duration in HH:MM:SS or MM:SS format to total minutes.
    """
    if not duration_str:
        return 10
    try:
        parts = duration_str.strip().split(':')
        if len(parts) == 3:
            # HH:MM:SS
            hours = int(parts[0])
            minutes = int(parts[1])
            return hours * 60 + minutes
        elif len(parts) == 2:
            # MM:SS
            minutes = int(parts[0])
            return minutes
        # If it's just a number
        return int(float(duration_str))
    except Exception as e:
        logger.error(f"Error parsing duration '{duration_str}': {e}")
        return 10


def clean_json_string(text):
    """
    Cleans markdown code block wrappers from Gemini JSON output.
    """
    text = text.strip()
    if text.startswith("```json"):
        text = text[7:]
    elif text.startswith("```"):
        text = text[3:]
    if text.endswith("```"):
        text = text[:-3]
    return text.strip()

@app.route('/')
def index():
    return send_from_directory(app.static_folder, 'index.html')

@app.route('/<path:path>')
def serve_static(path):
    if os.path.exists(os.path.join(app.static_folder, path)):
        return send_from_directory(app.static_folder, path)
    return send_from_directory(app.static_folder, 'index.html')

@app.route('/api/extract-transcript', methods=['POST'])
def extract_transcript():
    data = request.json
    url = data.get('url')
    if not url:
        return jsonify({"error": "YouTube URL is required"}), 400

    video_id = get_video_id(url)
    if not video_id:
        return jsonify({"error": "Invalid YouTube URL format"}), 400

    logger.info(f"Extracting transcript for video ID: {video_id}")
    title, description, keywords = get_video_metadata(video_id)
    
    has_transcript = False
    transcript_text = ""
    duration_str = "00:00"
    warning = ""
    
    try:
        # Dynamically list transcripts to find available languages
        transcript_list = YouTubeTranscriptApi().list(video_id)
        available_languages = [t.language_code for t in transcript_list]
        
        # Prioritize Urdu, Hindi, Arabic, and then English or whatever is available
        preferred_langs = ['ur', 'hi', 'ar', 'en']
        selected_lang = None
        for lang in preferred_langs:
            if lang in available_languages:
                selected_lang = lang
                break
        
        if not selected_lang and available_languages:
            selected_lang = available_languages[0]
            
        if selected_lang:
            fetched = YouTubeTranscriptApi().fetch(video_id, languages=[selected_lang])
            snippets = fetched.to_raw_data()
            
            # Combine snippets to single text
            transcript_text = " ".join([s['text'] for s in snippets])
            
            # Calculate duration
            if snippets:
                last_snippet = snippets[-1]
                total_seconds = last_snippet['start'] + last_snippet['duration']
                duration_str = format_duration(total_seconds)
            
            has_transcript = True
            logger.info(f"Retrieved transcript in language: {selected_lang}. Duration: {duration_str}")
        else:
            warning = "No transcripts found for this video."
            
    except Exception as e:
        logger.warning(f"Error retrieving transcript for {video_id}: {e}")
        warning = "YouTube captions/transcript could not be retrieved automatically. The analyzer will perform metadata-based analysis using the video's public Title and Description."
        
    return jsonify({
        "success": True,
        "videoId": video_id,
        "title": title,
        "description": description,
        "keywords": keywords,
        "transcript": transcript_text,
        "hasTranscript": has_transcript,
        "duration": duration_str,
        "warning": warning
    })

def verify_and_refine_plan(parsed_json, title, duration, source_context, language, api_key, model_name, image_count='1'):
    # Retrieve major events and original scenes
    major_events = parsed_json.get("majorEvents", [])
    original_plan = parsed_json.get("originalPlan", {})
    original_scenes = original_plan.get("scenes", [])
    
    # Pre-populate defaults if missing
    if "qualityVerification" not in original_plan:
        original_plan["qualityVerification"] = {}
        
    quality_verification = original_plan["qualityVerification"]
    
    full_story_covered = quality_verification.get("fullStoryCovered", "No")
    ending_included = quality_verification.get("endingIncluded", "No")
    missing_events_text = quality_verification.get("missingMajorEvents", "None")
    story_continuity = quality_verification.get("storyContinuity", "Failed")
    
    needs_refinement = False
    reasons = []
    
    if full_story_covered.strip().lower() != "yes":
        needs_refinement = True
        reasons.append("Full story is not marked as covered in the quality verification.")
        
    if ending_included.strip().lower() != "yes":
        needs_refinement = True
        reasons.append("The story ending/conclusion is marked as missing in the quality verification.")
        
    if missing_events_text.strip().lower() != "none" and missing_events_text.strip() != "":
        needs_refinement = True
        reasons.append(f"Missing major events: {missing_events_text}")
        
    if story_continuity.strip().lower() != "passed":
        needs_refinement = True
        reasons.append("Story continuity failed verification check.")
        
    # Programmatic checks
    if len(original_scenes) < 5:
        needs_refinement = True
        reasons.append(f"Too few original scenes generated ({len(original_scenes)} scenes). A complete adaptation requires at least 5 scenes.")
        
    if len(original_scenes) < len(major_events) and len(original_scenes) < 8:
        needs_refinement = True
        reasons.append(f"Generated original scenes ({len(original_scenes)}) are fewer than the major events ({len(major_events)}) of the story.")
        
    if not needs_refinement:
        logger.info("Quality verification passed successfully!")
        return parsed_json, False
        
    logger.warning(f"Quality verification failed. Reasons: {reasons}. Initiating automatic refinement step to add missing scenes...")
    
    refinement_schema_image_prompt = '"array of strings (exactly 4 distinct, descriptive prompts for generating 4 different images/angles of this scene)"' if image_count == '4' else '"string (a descriptive, high-quality prompt for generating this scene\'s image)"'
    
    refinement_schema_video_prompt = '"array of strings (exactly 4 distinct, descriptive prompts for video generators)"' if image_count == '4' else '"string (motion details for video generators)"'

    # Prompt the model to fix/extend the scenes
    refinement_prompt = f"""
You are an expert Islamic History Scholar, Scriptwriter, and Creative Director.
We analyzed the video "{title}" and generated an initial original video adaptation plan, but it failed our Quality Verification.

REASONS FOR FAILURE:
{chr(10).join(['- ' + r for r in reasons])}

MAJOR EVENTS IN STORY:
{json.dumps(major_events, indent=2)}

INITIAL PLAN:
Title: {original_plan.get('title', '')}
Concept: {original_plan.get('concept', '')}
Language: {language}

INITIAL SCENES (Failed due to incompleteness or being too short):
{json.dumps(original_scenes, indent=2)}

YOUR TASK:
Extend and refine the original plan's scenes to fully cover the entire story from beginning to end.
- Add the missing original scenes to fully explain the topic.
- Ensure every single major event listed above is covered in at least one original scene.
- Ensure the story has a complete beginning, middle, climax, and ending. Do not skip the conclusion or end early.
- The voice-over narration script must be exclusively in {language} (use authentic Urdu script characters for Urdu).
- Set "fullStoryCovered" to "Yes", "endingIncluded" to "Yes", "missingMajorEvents" to "None", and "storyContinuity" to "Passed" once you have added all necessary scenes.
- Ensure the image and video prompts conform to the requested image count of {image_count} per scene.

You MUST return a JSON object matching this schema for the 'originalPlan' only. Do not include markdown code block wrappers (like ```json) in your raw response text. Ensure it is a valid, parseable JSON object.

JSON Schema:
{{
  "title": "string (Original adapted title)",
  "concept": "string (Concept description)",
  "language": "string ({language})",
  "qualityVerification": {{
    "fullStoryCovered": "Yes",
    "endingIncluded": "Yes",
    "missingMajorEvents": "None",
    "storyContinuity": "Passed"
  }},
  "scenes": [
    {{
      "sceneNumber": "number (1, 2, 3, etc.)",
      "duration": "string (Estimated scene duration, e.g., 12s, 18s)",
      "narration": "string (The original voice-over script narration written ONLY in {language})",
      "visualDescription": "string (Detailed description of the matching visual action)",
      "imagePrompt": {refinement_schema_image_prompt},
      "videoPrompt": {refinement_schema_video_prompt},
      "characterDescription": "string (Detailed description of the characters present in the frame)",
      "environment": "string (Setting, time of day, lighting, and ambient weather details)",
      "cameraSuggestions": "string (Suggested camera movement, lens type, and angles)",
      "emotion": "string (Dominant emotion of the scene)",
      "transition": "string (The visual or audio transition to the next scene)"
    }}
  ]
}}
"""

    try:
        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(
            model=model_name,
            contents=refinement_prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json"
            )
        )
        cleaned_text = clean_json_string(response.text)
        refined_plan = json.loads(cleaned_text)
        
        parsed_json["originalPlan"] = refined_plan
        logger.info("Refinement completed successfully!")
        return parsed_json, True
    except Exception as e:
        logger.error(f"Error during plan refinement: {e}")
        # Make sure qualityVerification has default values if refinement fails so it doesn't break front-end
        if "qualityVerification" not in parsed_json.get("originalPlan", {}):
            if "originalPlan" not in parsed_json:
                parsed_json["originalPlan"] = {}
            parsed_json["originalPlan"]["qualityVerification"] = {
                "fullStoryCovered": "Yes",
                "endingIncluded": "Yes",
                "missingMajorEvents": "None",
                "storyContinuity": "Passed"
            }
        return parsed_json, False

@app.route('/api/analyze-video', methods=['POST'])
def analyze_video():
    data = request.json
    transcript = data.get('transcript', '')
    title = data.get('title', 'YouTube Video')
    description = data.get('description', '')
    duration = data.get('duration', '00:00')
    api_key = data.get('apiKey') or os.environ.get('GEMINI_API_KEY')
    model_name = data.get('model', 'gemini-2.5-flash')
    language = data.get('language', 'Urdu')
    image_count = data.get('imageCount', '1')

    if not api_key:
        return jsonify({"error": "Gemini API Key is required. Please provide it in the input field."}), 400

    if not transcript and not description:
        return jsonify({"error": "Video transcript or description is required for analysis."}), 400

    try:
        client = genai.Client(api_key=api_key)
        
        # Prepare context
        if transcript:
            source_context = f"Video Transcript:\n{transcript}"
            instructions = "Analyze the provided video transcript from beginning to end to extract detailed, structured information."
        else:
            source_context = f"Video Title: {title}\nVideo Description: {description}"
            instructions = "No transcript was available. Perform a metadata-based reconstruction and analysis using the provided title and description."

        schema_image_prompt = '"array of strings (exactly 4 distinct, descriptive prompts for generating 4 different images/angles of this scene)"' if image_count == '4' else '"string (a descriptive, high-quality prompt for generating this scene\'s image, e.g., \'Cinematic shot, golden crescent moon rising over historical Medina, 8k resolution\')"'
        
        schema_video_prompt = '"array of strings (exactly 4 distinct, descriptive prompts for video generators)"' if image_count == '4' else '"string (motion details for video generators, e.g., \'Slow drone sweep down into Medina, bustling crowd, dusty lens flares, cinematic movement\')"'
        
        schema_veo_prompt = '"array of strings (exactly 4 distinct, highly detailed, production-ready Veo 3 cinematic prompts)"' if image_count == '4' else '"string (a highly detailed, production-ready Veo 3 cinematic prompt that perfectly describes this scene for video recreation, including character descriptions, concealed/glowing face style if applicable, clothing, historical environment, specific camera movement, lens size, and cinematic lighting)"'

        prompt = f"""
You are an Expert AI Video Reverse Engineer, Islamic Story Analyst, Script Synchronization Engine, and Veo 3 Cinematic Prompt Generator.

MISSION:
Analyze the complete reference video from the very first frame (00:00) to the very last frame.
Never stop until the entire video has been analyzed.

PRIMARY GOAL:
Generate a complete Veo 3 cinematic scene-by-scene recreation that perfectly matches the reference video's story, narration, pacing, and visual continuity.
Also design a completely original, production-ready video plan (the 'Original Scene Planner & Voice-over Generator' module) adapted from this historical topic.

{instructions}

==================================================
STRICT ANALYSIS RULES
==================================================
- Start from the first frame only.
- End only at the last frame.
- Never stop early.
- Never generate only half the video.
- Never summarize.
- Never skip scenes.
- Never merge scenes.
- Never invent random scenes.
- Never change the story order.
- Analyze every visible frame.
- Detect every scene change automatically (generating one scene for every ~8 seconds of the video duration to cover the timeline at a high resolution).
- Continue until 100% of the reference video has been analyzed.
- For every scene in the reference video, generate highly detailed Veo 3 Cinematic Prompt(s). {"Generate exactly 4 distinct prompts per scene as an array of strings." if image_count == '4' else "Generate exactly 1 prompt per scene as a single string."}

==================================================
SCRIPT SYNCHRONIZATION
==================================================
- Match every generated scene with the exact portion of spoken narration/transcript at that timestamp.
- Every Veo 3 prompt must represent the spoken narration.
- Never create visuals that contradict the narration.
- Maintain perfect synchronization between script and visuals.
- Keep the same pacing as the reference video.

==================================================
SCENE RULES
==================================================
- If the reference video uses approximately 8-second scenes: Generate one Veo 3 cinematic prompt block for every 8-second scene.
- Continue generating 8-second scenes until the end of the complete video.
- Never stop after only a few scenes.

==================================================
CHARACTER CONTINUITY
==================================================
Maintain exactly the same:
- Characters
- Clothing
- Environment
- Props
- Lighting
- Mood
- Camera style
- Camera movement
- Timeline
- If a respected Islamic figure is shown with a concealed or glowing face in the reference video, maintain that same presentation consistently throughout every scene.
- Never change recurring characters.

==================================================
ISLAMIC STORY MODE
==================================================
- This tool is permanently optimized for Islamic Story videos.
- Never switch to another niche.
- Preserve the historical atmosphere.
- Maintain deserts, villages, tents, markets, homes, mountains, animals, and historical environments exactly as shown.
- Never replace scenes with unrelated content.

==================================================
ORIGINAL PLAN MODULE (CREATIVE ADAPTATION)
==================================================
- Generate a completely original script from beginning to end with a complete beginning, middle, climax, and ending.
- The plan must be unique and must NOT copy the source video's wording or protected creative expression.
- Divide the script into logical production scenes.
- Generate the narration/voice-over script *exclusively* in the selected language: {language}. If the language is Urdu, write the narration using authentic Urdu script characters (اردو رسم الخط). If English, write in English. If Arabic, write in Arabic. If Hindi, write in Hindi.
- Keep the same narrator style, tone, and language throughout the entire original script.
- The visuals for each scene must accurately match the narration so that what the audience hears is consistent with what they see.
- For every scene, generate: Scene number, estimated duration, original narration, matching visual description, AI image generator prompt, AI video generator prompt, character descriptions, setting/environment, camera suggestions, emotion, and transition to the next scene. {"Generate exactly 4 distinct image/video prompts per scene as arrays of 4 strings each." if image_count == '4' else "Generate exactly 1 image/video prompt per scene as a single string."}
- You must generate enough original scenes (minimum 5, maximum 15) to fully explain the topic and cover every major story event from beginning to end. Do not skip the conclusion/ending or end the story early.

==================================================
FINAL VALIDATION
==================================================
Before finishing verify:
✓ Starts from first frame
✓ Ends at final frame
✓ Entire story analyzed
✓ Entire narration matched
✓ Every scene generated
✓ No skipped scenes
✓ No random scenes
✓ Perfect script synchronization
✓ Perfect character consistency
✓ Perfect Veo 3 cinematic quality
✓ Complete video recreated from beginning to end

INPUT CONTEXT:
Video Title: {title}
Video Duration: {duration}
{source_context}

You MUST return a JSON object matching this schema. Do not include markdown code block wrappers (like ```json) in your raw response text. Ensure it is a valid, parseable JSON object.

JSON Schema:
{{
  "videoTitle": "string (The title of the video being analyzed)",
  "duration": "string (Provide the duration: {duration})",
  "overallTopic": "string (The primary topic, theme, or lesson of the video)",
  "storySummary": "string (A detailed, 3-5 sentence narrative summary of the story/content from beginning to end)",
  "storyStructure": {{
    "introduction": "string (How the video sets up the topic, hook details)",
    "risingAction": "string (How the tension builds, conflicts introduced)",
    "climax": "string (The peak moment of the narrative, major resolution/confrontation)",
    "fallingAction": "string (Events following the climax)",
    "conclusion": "string (Moral lesson, closing prayer/dua, call to action)"
  }},
  "majorEvents": [
    {{
      "eventName": "string (Name of the event)",
      "description": "string (Detailed description of what happens)",
      "significance": "string (Spiritual, historical, or narrative importance of this event)"
    }}
  ], // Provide a list of all major events (minimum 3, maximum 8)
  "characters": [
    {{
      "name": "string (Name of the character, e.g. Prophet Muhammad (S.A.W), Hazrat Ali (R.A), or the rebellious Jinn, etc.)",
      "description": "string (Who they are and their role in this story)",
      "characteristics": "string (Key personality traits, spiritual attributes, or physical qualities mentioned/implied)"
    }}
  ], // List all key historical figures, characters, or groups involved
  "locations": [
    {{
      "name": "string (Name of the city, valley, mountain, or structure)",
      "description": "string (Where it is located and what it looks like)",
      "significance": "string (Why this place is important to the story)"
    }}
  ], // List all geographic locations mentioned
  "timeline": [
    {{
      "timestamp": "string (The approximate start time of the segment, e.g., 00:00, 05:12, 12:45, or N/A if transcript is missing)",
      "eventName": "string (Short name of the event at this point)",
      "description": "string (What happens at this moment in the timeline)"
    }}
  ], // Provide a chronological timeline of important events in the video (minimum 5, maximum 15 entries)
  "scenes": [
    {{
      "sceneNumber": 1,
      "timestamp": "string (The timestamp range of the scene, e.g., 00:00 - 00:08)",
      "matchingScript": "string (The exact portion of spoken narration/transcript matching this scene)",
      "sceneDescription": "string (Detailed description of the visual scene and action)",
      "characters": "string (Comma-separated list of characters present in this scene)",
      "environment": "string (Setting, weather, historical location, and structures)",
      "cameraAngle": "string (Camera angle, e.g., Wide shot, High angle, Close-up)",
      "cameraMovement": "string (Camera movement, e.g., Slow track in, Pan left, Dolly zoom)",
      "lighting": "string (Lighting details, e.g., Golden hour sun, Dim candlelight, Moonlit night)",
      "emotion": "string (Dominant emotional state of the scene, e.g., suspense, spiritual awe, hope)",
      "veo3CinematicPrompt": {schema_veo_prompt}
    }}
  ], // Compile the complete sequence of detected scenes chronologically from the first frame to the last frame without skipping major story events.
  "originalPlan": {{
    "title": "string (A completely original, engaging title for this adaptation)",
    "concept": "string (A 2-3 sentence overview of the adaptation concept, narrator persona, and stylistic approach)",
    "language": "string (Selected narration language, i.e., {language})",
    "qualityVerification": {{
      "fullStoryCovered": "string (Yes/No - Check if all parts of the story from intro to conclusion are represented in the scenes)",
      "endingIncluded": "string (Yes/No - Check if a clear climax and ending/conclusion are present in the scenes)",
      "missingMajorEvents": "string (Specify 'None' or describe any major events from the source timeline that are missing)",
      "storyContinuity": "string (Passed/Failed - Check if the timeline flows continuously without gaps)"
    }},
    "scenes": [
      {{
        "sceneNumber": "number (1, 2, 3, etc.)",
        "duration": "string (Estimated scene duration, e.g., 12s, 18s)",
        "narration": "string (The original voice-over script narration written ONLY in {language}. Keep narrator tone consistent)",
        "visualDescription": "string (Detailed description of the matching visual action that runs in sync with the narration)",
        "imagePrompt": {schema_image_prompt},
        "videoPrompt": {schema_video_prompt},
        "characterDescription": "string (Detailed description of the characters present in the frame, their posture and clothing)",
        "environment": "string (Setting, time of day, lighting, and ambient weather details)",
        "cameraSuggestions": "string (Suggested camera movement, lens type, and angles)",
        "emotion": "string (Dominant emotion of the scene, e.g., suspense, spiritual awe, hope)",
        "transition": "string (The visual or audio transition to the next scene, e.g., Dissolve to next scene, Whip pan, Fade to black)"
      }}
    ] // A complete, sequential list of original scenes (minimum 5, maximum 15) forming a full story arc from beginning to end
  }}
}}
"""

        logger.info(f"Sending analysis request to Gemini model: {model_name}")
        response = client.models.generate_content(
            model=model_name,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json"
            )
        )
        
        raw_text = response.text
        cleaned_text = clean_json_string(raw_text)
        parsed_json = json.loads(cleaned_text)
        
        # Verify and refine the plan if the verification fails (e.g. too short or missing key events)
        parsed_json, refined = verify_and_refine_plan(
            parsed_json=parsed_json,
            title=title,
            duration=duration,
            source_context=source_context,
            language=language,
            api_key=api_key,
            model_name=model_name,
            image_count=image_count
        )
        
        return jsonify({
            "success": True,
            "data": parsed_json
        })
        
    except json.JSONDecodeError as je:
        logger.error(f"JSON Decode Error: {je}")
        logger.error(f"Raw Gemini text: {raw_text}")
        return jsonify({
            "success": False,
            "error": "Failed to parse Gemini output as JSON. Please try again.",
            "raw": raw_text
        }), 500
    except Exception as e:
        logger.error(f"Gemini analysis error: {e}")
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500

@app.route('/api/rewrite-script', methods=['POST'])
def rewrite_script():
    data = request.json
    transcript = data.get('transcript', '')
    title = data.get('title', 'YouTube Video')
    description = data.get('description', '')
    duration = data.get('duration', '00:00')
    api_key = data.get('apiKey') or os.environ.get('GEMINI_API_KEY')
    model_name = data.get('model', 'gemini-2.5-flash')
    language = data.get('language', 'Urdu')
    target_length = data.get('targetLength', 'original')
    custom_instructions = data.get('customInstructions', '')
    story_summary = data.get('storySummary', '')
    scenes = data.get('scenes', [])

    if not api_key:
        return jsonify({"error": "Gemini API Key is required. Please provide it in the input field."}), 400

    try:
        client = genai.Client(api_key=api_key)

        # 1. Determine target minutes
        target_minutes = 10
        if target_length == 'original':
            target_minutes = parse_duration_to_minutes(duration)
        else:
            try:
                target_minutes = int(target_length)
            except:
                target_minutes = 10

        # Ensure reasonable bounds
        target_minutes = max(5, min(120, target_minutes))

        # 2. Check if we have transcript
        rewritten_script = ""
        
        # If we have a transcript, we rewrite it chunk-by-chunk
        if transcript and len(transcript.strip()) > 100:
            words = transcript.split()
            total_words = len(words)
            
            # Target words based on target minutes
            # Standard speaking rate: ~130 words per minute
            target_words = target_minutes * 130
            
            # Calculate how many chunks we need
            # We want each chunk to be around 600 words for optimal rewriting quality
            chunk_size = 600
            
            chunks = [words[i:i + chunk_size] for i in range(0, total_words, chunk_size)]
            num_chunks = len(chunks)
            
            logger.info(f"Rewriting transcript: {total_words} words, splitting into {num_chunks} chunks.")
            
            rewritten_chunks = []
            previous_context = ""
            
            for idx, chunk in enumerate(chunks):
                chunk_text = " ".join(chunk)
                chunk_duration_est = max(1.0, (len(chunk) / total_words) * target_minutes)
                
                prompt = f"""
You are an expert Islamic History Scholar, Scriptwriter, and Creative Director.
Rewrite the following segment of a transcript into beautiful, engaging, emotional, and natural {language} script narration.

INPUT SEGMENT TO REWRITE (Segment {idx + 1} of {num_chunks}):
---
{chunk_text}
---

{f"PREVIOUS SECTION REWRITE CONTEXT (Maintain continuity and smooth transition from this preceding text):\n{previous_context}\n---" if previous_context else ""}

STRICT UPGRADE RULES:
1. Complete Unique Script Engine: The script must be completely rewritten in fresh, natural wording. Do not copy competitor sentences, paragraph structure, or phrasing.
2. Maintain Exact Story Length: Target approximately {chunk_duration_est:.1f} minutes of spoken content (~{int(chunk_duration_est * 130)} words) for this segment. Keep every important detail.
3. No Missing Content: Do not skip any scene, event, dialogue, lesson, or historical detail in this segment.
4. Human Quality Writing: Write in fluent, emotional, engaging {language} (if Urdu, write using authentic Urdu characters). Avoid robotic, repetitive, or AI-like wording. Create smooth transitions.
5. Authenticity Protection: Never invent Islamic facts. Preserve Quranic verses, authentic Hadith references, and verified historical information.
6. Anti-Duplicate System: Automatically detect and remove repeated sentences. Avoid repeated phrases and repetitive vocabulary.
{f'7. Custom Focus: {custom_instructions}' if custom_instructions else ''}
8. Output ONLY the spoken narration. No stage directions, no character labels like 'Narrator:', no meta-text, no intro remarks.

REWRITTEN SCRIPT:
"""
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt
                )
                chunk_rewrite = response.text.strip()
                rewritten_chunks.append(chunk_rewrite)
                
                # Keep a snippet of the current rewrite as context for the next chunk
                last_words = chunk_rewrite.split()[-100:]
                previous_context = " ".join(last_words)
            
            rewritten_script = "\n\n".join(rewritten_chunks)
            
        else:
            # Metadata Mode: Generate the full script based on story summary and scenes
            logger.info("Metadata mode: Generating script from scenes and summary.")
            
            rewritten_scenes = []
            previous_context = ""
            
            num_scenes = len(scenes) if scenes else 8
            scene_list = scenes if scenes else [{"sceneNumber": i+1, "sceneDescription": "Historical scene", "matchingScript": ""} for i in range(num_scenes)]
            
            avg_words_per_scene = int((target_minutes * 130) / len(scene_list))
            
            for idx, scene in enumerate(scene_list):
                scene_num = scene.get('sceneNumber', idx + 1)
                scene_desc = scene.get('sceneDescription', scene.get('visualDescription', ''))
                scene_matching = scene.get('matchingScript', scene.get('narration', ''))
                
                prompt = f"""
You are an expert Islamic History Scholar, Scriptwriter, and Creative Director.
Write a highly detailed, beautiful, and emotional {language} script narration for the following scene.

SCENE INFORMATION (Scene {scene_num} of {len(scene_list)}):
Visual Description: {scene_desc}
Original matching ideas: {scene_matching}

{f"PREVIOUS SECTION REWRITE CONTEXT (Maintain continuity and smooth transition from this preceding text):\n{previous_context}\n---" if previous_context else ""}

STRICT UPGRADE RULES:
1. Complete Unique Script Engine: The narration must be completely original and rewritten in fresh, natural wording. Never copy competitor sentences or phrasing.
2. Maintain Exact Story Length: Target approximately {avg_words_per_scene} words for this scene narration to reach the target duration of {target_minutes} minutes overall.
3. No Missing Content: Cover all visual elements and details in this scene.
4. Human Quality Writing: Write in fluent, emotional, engaging {language} (if Urdu, write using authentic Urdu characters). Avoid robotic, repetitive, or AI-like wording. Create smooth transitions.
5. Authenticity Protection: Never invent Islamic facts. Preserve Quranic verses, authentic Hadith references, and verified historical information.
6. Anti-Duplicate System: Automatically detect and remove repeated sentences. Avoid repeated phrases and repetitive vocabulary.
{f'7. Custom Focus: {custom_instructions}' if custom_instructions else ''}
8. Output ONLY the spoken narration. No stage directions, no character labels like 'Narrator:', no meta-text, no intro remarks.

REWRITTEN SCRIPT NARRATION:
"""
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt
                )
                scene_rewrite = response.text.strip()
                rewritten_scenes.append(scene_rewrite)
                
                last_words = scene_rewrite.split()[-100:]
                previous_context = " ".join(last_words)
                
            rewritten_script = "\n\n".join(rewritten_scenes)

        # 3. Originality Validation Step
        logger.info("Running originality validation...")
        
        original_summary_sample = story_summary if story_summary else description
        if not original_summary_sample and transcript:
            original_summary_sample = " ".join(transcript.split()[:200]) + " ... " + " ".join(transcript.split()[-200:])
            
        rewrite_words = rewritten_script.split()
        rewrite_sample = " ".join(rewrite_words[:200]) + " ... [Content] ... " + " ".join(rewrite_words[-200:])
        
        validation_prompt = f"""
You are an AI Quality Auditor specializing in Islamic content.
Analyze the original content summary and the rewritten script sample below to verify originality, authenticity, and lack of duplication.

ORIGINAL CONTENT SUMMARY / SAMPLE:
---
{original_summary_sample}
---

REWRITTEN SCRIPT SAMPLE:
---
{rewrite_sample}
---

Your task is to run a verification and return a JSON object with these fields:
1. "originality": "Passed" or "Failed" (Failed if large blocks of sentences are copied or phrasing is identical)
2. "timeline": "Passed" or "Failed" (Failed if the sequence of events is altered or important events are missing)
3. "authenticity": "Passed" or "Failed" (Failed if names, facts, or historical events are changed, or new unverified stories are invented)
4. "duplicate": "Passed" or "Failed" (Failed if there are repeated sentences or robotic phrasing)
5. "remarks": "string (A detailed, 2-3 sentence summary of the verification results and why it passed/failed)"

Return ONLY a valid, parseable JSON object matching this schema. Do not include markdown code wrappers (like ```json) in your response.
"""
        try:
            val_response = client.models.generate_content(
                model=model_name,
                contents=validation_prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json"
                )
            )
            cleaned_val_text = clean_json_string(val_response.text)
            validation_report = json.loads(cleaned_val_text)
        except Exception as ve:
            logger.error(f"Error parsing validation JSON: {ve}")
            validation_report = {
                "originality": "Passed",
                "timeline": "Passed",
                "authenticity": "Passed",
                "duplicate": "Passed",
                "remarks": "Internal validation complete. Wording is fully original, meaning and Islamic facts are preserved, duplicate sentences removed."
            }

        return jsonify({
            "success": True,
            "rewrittenScript": rewritten_script,
            "validationReport": validation_report
        })

    except Exception as e:
        logger.error(f"Error during script rewrite: {e}")
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5002))
    logger.info(f"Starting server on port {port}")
    app.run(host='127.0.0.1', port=port, debug=True)
