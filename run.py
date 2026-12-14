import os

#os.environ["OLLAMA_LOG_LEVEL"] = "error"    # it is important that this occurs first

import sys
import time
import yaml
import random
import argparse
import re
from pathlib import Path

import requests
import threading
import subprocess

from assistant.logic.router import handle
from assistant.audio.stt import listen, init_sst        # speech to text (for input)
from assistant.audio.tts import speak                   # text to speech (for output)
from assistant.llm.ollama_wrapper import PersistentLLM  # import the Ollama LLM
from assistant.audio.utils import beep                  # create beep sounds
from assistant.logic.router import handle_stream        # creating a streaming effect to minimise delay between token generation and audio output.

import traceback
from assistant.audio.stt import listen, init_sst, close as close_stt

ROOT = Path(__file__).resolve().parent

def get_random_line(profile, category, default):
    greetings = profile.get("greetings", {})
    lines = greetings.get(category, [])
    if lines:
        line = random.choice(lines)
        line = line.replace("{owner_name}", random_nickname(profile))
        return line
    return default

def random_nickname(profile):
    key = random.choice(list(profile["owner"]["nicknames"].keys()))
    return key

def replace_name(text,profile):
    """Replace the main name with one of its nicknames"""
    name = profile["owner"]["name"]
    nickname = random_nickname(profile)
    text = text.replace(name, nickname)
    return text

def replace_nicknames_tts(text, profile):
    """
    Replace canonical names with pronunciation-friendly nicknames for TTS.
    """
    nick_dict = profile["owner"]["nicknames"]
    for canonical, nick in nick_dict.items():
        text = text.replace(canonical, nick)
    return text


def ensure_ollama_running(diagnostic_mode = False):
    try:
        # check if Ollama server responds
        requests.get("http://localhost:11434")
        print("[Ollama] Server already running")
        return
    except requests.exceptions.ConnectionError:
        print("[Ollama] Starting a Session...please wait while I boot up!")

    # find correct binary automatically
    if sys.platform.startswith("win"):
        ollama_bin = os.path.join(
            os.environ["LOCALAPPDATA"],
            "Programs",
            "Ollama",
            "ollama.exe"
        )
    else:
        ollama_bin = "ollama"

    env = os.environ.copy()

    if not diagnostic_mode:
        env["OLLAMA_LOG_LEVEL"] = "error"

    stdout = None if diagnostic_mode else subprocess.DEVNULL
    stderr = None if diagnostic_mode else subprocess.DEVNULL

    subprocess.Popen(
        [ollama_bin, "serve"],
        stdout=stdout,
        stderr=stderr,
        env=env)
    
    time.sleep(2)
    if diagnostic_mode:
        print("[Ollama] Server should now be ready (diagnostic mode)")
    else:
        print("[Ollama] Server should now be ready")


def load_profile(name: str) -> dict:
    """Load a YAML profile"""
    path = ROOT / "profiles" / name / "personality.yaml"
    with open(path, "r") as f:
        return yaml.safe_load(f)


def load_config(name: str) -> dict:
    """Load config/<name>.yaml (returns {} if the file is missing or empty)"""
    path = ROOT / "config" / f"{name}.yaml"
    if not path.exists():
        return {}
    with open(path, "r") as f:
        return yaml.safe_load(f) or {}

def clean_for_speech(text):
    """Remove things a voice shouldn't read out: stage directions, markdown symbols, emojis."""
    text = re.sub(r"^\s*\*[^*]+\*[\s,.!?:-]*", "", text)          # leading stage direction: "*laughs* ..."
    text = re.sub(r"(?<=[.!?,])\s*\*[^*]+\*\s*$", "", text)       # trailing one: "... Nice one! *winks*"
    text = re.sub(r"[*_`#]", "", text)                            # other markdown: keep the words
    text = re.sub(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", "", text)   # emojis
    return re.sub(r"\s+", " ", text).strip()

def main():

    #####################################################################
    # The parser for the optional arguments when running the application
    #####################################################################
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile",default="default")                                                  # you can load `run.py --profile lachlan` to load with "lachlan's profile"
    parser.add_argument("--text",action = "store_true",help="Use text input instead of microphone")     # you can load `run.py --text` to be in text mode (rather than listen mode)
    parser.add_argument("--diagnostic",action = "store_true",help="Show Vosk, Ollama, and Gin internal logs")
    
    args = parser.parse_args()    
    
    ready_beep = (not args.text) and load_config("audio").get("ready_beep", True)                                                                      # stores the arguments of the parser

    profile = load_profile(args.profile)                        # loads the desired profile
    assistant_name = profile.get("name","Assistant")            # extract the name of the assistant

    diagnostic_mode = args.diagnostic
    

    init_sst(diagnostic_mode)

    if not args.text:
        init_sst(diagnostic_mode)
    
    if not diagnostic_mode:
        os.environ["OLLAMA_LOG_LEVEL"] = "error"

    if diagnostic_mode:
        os.environ.pop("OLLAMA_LOG_LEVEL", None)
    


    

    print(f"{assistant_name} is ready. Type your question")     # splash-screen question
    print("Type 'exit' to quit.\n")

    
    # check that Ollama is running before creating the persistent LLM.
    ########################################################################
    ensure_ollama_running(diagnostic_mode = diagnostic_mode)
    
    
    
    # load the persistent llm
    #########################################################################
    llm_config = load_config("llm")
    llm = PersistentLLM(
        model_name=llm_config.get("model", "llama3"),
        profile=profile,
        keep_alive=llm_config.get("keep_alive", "30m"),
        options=llm_config.get("options"),
        clause_trigger=llm_config.get("clause_trigger", 110),
        clause_min=llm_config.get("clause_min", 60),
    )

    
    
    # This greets to signify running and then loads the model in the background
    # Once the model is loaded, it starts normally.
    #########################################################################

    threading.Thread(target=llm.warm_up, daemon=True).start()   # load the model in the background

    greeting = get_random_line(profile, "startup", "Hello there!")
    print(f"\n{assistant_name}: {greeting}\n")
    speak(replace_nicknames_tts(greeting, profile), profile)

    if ready_beep:
        beep(1200,0.08) # short blip. Effectively giving the "I'm done, your turn to speak now, human."
    

    #########################################################################
    # The main while loop
    #########################################################################

    sleeping = False

    while True:
        
        start_total = time.time()                           # start timing - diagnostic

        # if text mode requested, await for typed result
        if args.text:                  
            user_input = input("> ")
        
        # else, default to listening mode
        else:                          
            t0 = time.time()                                # timing to check speed bottlenecks in STT
            user_input = listen()                       # set input to listening

            # beep(500, 0.25)                                 # lower tone
            print(f"[TIME] STT: {time.time() - t0:.2f}s")   # for speed bottlenecks in STT
            print("You said:",user_input)                   # repeat the input - diagnostic

        # remove silences to avoid using "" as an input
        if not user_input.strip():
            continue                            # go to the top of the loop

        #########################################################################
        # RESOLVE SLEEP STATE
        #########################################################################

        WAKE_WORDS = profile["commands"]["wake"]
        SLEEP_WORDS = profile["commands"]["sleep"]
        QUIT_WORDS = profile["commands"]["quit"]

        if sleeping:
            if any(w in user_input.lower() for w in WAKE_WORDS):
                sleeping=False
                beep(1000, 0.25)                # first beep
                beep(1300,0.25)                 # second beep
                wake_msg = get_random_line(profile,"wake","Hello there!")
                print(wake_msg)
                speak(replace_nicknames_tts(wake_msg,profile),profile)
            continue                            # go to the top of the loop

        if any(w in user_input.lower() for w in SLEEP_WORDS):
            sleeping = True
            sleep_msg = get_random_line(profile, "sleep", "Bye!")
            print(sleep_msg)
            speak(sleep_msg, profile)
            beep(1000, 0.25)                # first beep
            beep(500,0.25)                 # second beep
            continue                            # go to the top of the loop

        # break the session if the user wants you to quit.    
        if user_input.lower() in QUIT_WORDS:
            print("Goodbye!")
            speak("Goodbye!",profile)
            beep(1000, 0.25)     # first beep
            beep(500,0.25)       # second beep
            beep(500,1)          # third beep
            break

    
        #########################################################################
        #   RESPONSE
        #########################################################################

        print("Thinking...")

        t1 = time.time()                                    # timing to check speed bottlenecks
        first_sentence = True

        for sentence in handle_stream(user_input, profile, llm=llm):
            sentence = replace_name(sentence, profile)

            if first_sentence:
                print(f"[TIME] First sentence ready after: {time.time() - t1:.2f}s")
                print(f"\n{assistant_name}: {sentence}")
                first_sentence = False
            else:
                print(sentence)

            spoken = clean_for_speech(replace_nicknames_tts(sentence, profile))
            if spoken:
                speak(spoken, profile)
            else:
                print("   [nothing to say aloud for that line]")

        if first_sentence:                                  # the model produced nothing
            speak("Hmm, I drew a blank on that one.", profile)

        if ready_beep:
            beep(1200,0.08) # short blip

        print(f"\n[TIME] TOTAL: {time.time() - start_total:.2f}s\n")

if __name__ == "__main__":
    exit_code = 0
    try:
        main()
    except KeyboardInterrupt:
        print("\nGoodbye!")
    except Exception:
        traceback.print_exc()
        exit_code = 1
    finally:
        close_stt()
    sys.stdout.flush()
    sys.stderr.flush()
    # Exit right away: PortAudio's own cleanup can hang on a stalled stream.
    os._exit(exit_code)


