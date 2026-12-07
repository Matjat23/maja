"""Start Maja's desktop window with: python main.py"""

from datetime import date, datetime
from pathlib import Path
import ctypes
import json
import os
import queue
import re
import shutil
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox

from brain import BrainError, OllamaBrain
from camera import CAMERA_AVAILABLE, Camera, CameraError, photo_for_model, preview_png
from agenda import AGENDA_AVAILABLE, Agenda, AgendaError, describe_event
from jobs import JobRunner
from markdown import markdown_runs
from memory import Memory
from cloud import CLOUD_AVAILABLE, CloudBrain
from library import Library, LibraryError
from maja import Maja, describe_update, task_label
from reminders import DUE_FORMAT, REPEAT_LABELS, describe_due, first_due, guess_repeat, notify
from server import SERVER_AVAILABLE, PhoneServer, new_key
from voice import (NEURAL_VOICE_AVAILABLE, VOICE_INPUT_AVAILABLE, VOICE_OUTPUT_AVAILABLE,
                   Listener, Speaker, VoiceError, WakeListener, installed_voices,
                   output_devices, output_index)

try:
    import qrcode
except ImportError:
    qrcode = None


BG = "#1b1525"
PANEL = "#2a2038"
PINK = "#f4a4d4"
WHITE = "#f8f1fa"
RED = "#ff6b81"
GREY = "#6f6480"
SUBTITLE = "Your assistant, one step at a time"
REMINDER_CHECK_MS = 15_000
JOB_PREFIX = re.compile(r"^\s*(?:job|work on)\s*:\s*(.+)$", re.IGNORECASE | re.DOTALL)
# The "every Monday at 8," part at the start of a scheduled job, which isn't part of the task.
SCHEDULE_WORDS = re.compile(r"^\s*(?:every|each)\b[^,:]*[,:]\s*", re.IGNORECASE)
HERE = Path(__file__).parent
# Demo mode (py main.py --demo) uses a separate folder with its own notes, tasks, chat and
# sample documents, so recordings never show Matty's real data.
DEMO = "--demo" in sys.argv
DATA = HERE / "demo" if DEMO else HERE
DOCUMENTS = DATA / "documents"


def prepare_demo():
    """Copy the sample documents into the demo folder the first time."""
    DOCUMENTS.mkdir(parents=True, exist_ok=True)
    if not any(DOCUMENTS.iterdir()):
        for sample in (HERE / "demo_documents").iterdir():
            shutil.copy(sample, DOCUMENTS / sample.name)


def main():
    try:
        brain = OllamaBrain()
        if DEMO:
            prepare_demo()
        try:
            library = Library(DOCUMENTS, DATA / "library_db", brain)
        except LibraryError:
            library = None  # Maja explains how to install it when Matty asks about documents.
        maja = Maja(DATA / "maja_data.json", brain, library)
        if CLOUD_AVAILABLE:
            maja.cloud = CloudBrain(maja)  # Only used for "think:" and "search:" messages.
        if library is not None:
            maja.memory = Memory(library, brain, DATA / "chat_archive.jsonl")
        if AGENDA_AVAILABLE:
            maja.agenda = Agenda(maja, DATA / "calendar_cache", old_cache=DATA / "calendar_cache.ics")
            sample = HERE / "demo_documents" / "sample-calendar.ics"
            if DEMO and not maja.agenda.url and sample.exists():
                maja.change_setting("calendars", [{"name": "Sample calendar", "url": str(sample)}])
    except RuntimeError as error:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("Maja could not start", str(error))
        root.destroy()
        return

    listener = Listener() if VOICE_INPUT_AVAILABLE else None
    camera = Camera() if CAMERA_AVAILABLE else None
    speaker = Speaker(maja.setting("voice"), maja.setting("speaker_output"),
                      log=DATA / "voice_errors.log")
    # Only one thing may change Maja's data at a time: the window, the phone, or reminders.
    maja_lock = threading.Lock()

    if os.name == "nt":
        # Its own taskbar entry and icon, instead of being grouped under Python.
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Matjat23.Maja")
    root = tk.Tk()
    root.title("Maja 💜")
    if (HERE / "maja.ico").exists():
        root.iconbitmap(default=str(HERE / "maja.ico"))
    root.geometry("1000x660")
    root.minsize(760, 440)
    root.configure(bg=BG)

    title = tk.Label(root, text="Maja  ✨", font=("Segoe UI", 24, "bold"), bg=BG, fg=PINK)
    title.pack(anchor="w", padx=22, pady=(18, 2))
    subtitle = tk.Label(root, text=SUBTITLE, font=("Segoe UI", 10), bg=BG, fg=WHITE)
    subtitle.pack(anchor="w", padx=24, pady=(0, 12))

    # The input row is packed before the conversation so it never gets pushed out of a
    # small window; the conversation takes whatever space is left.
    row = tk.Frame(root, bg=BG)
    row.pack(side="bottom", fill="x", padx=20, pady=(0, 20))

    # The task panel on the right (filled by refresh_tasks below), packed before the
    # conversation for the same reason.
    task_panel = tk.Frame(root, bg=PANEL, width=270)
    task_panel.pack_propagate(False)
    if maja.setting("task_panel", True):
        task_panel.pack(side="right", fill="y", padx=(0, 20), pady=(0, 12))

    conversation = tk.Text(root, wrap="word", bg=PANEL, fg=WHITE, insertbackground=WHITE,
                           font=("Segoe UI", 11), relief="flat", padx=14, pady=14, state="disabled")
    conversation.pack(fill="both", expand=True, padx=20, pady=(0, 12))
    conversation.tag_configure("maja", foreground=PINK)
    # Styles for the Markdown in Maja's answers (see markdown.py).
    conversation.tag_configure("bold", font=("Segoe UI", 11, "bold"))
    conversation.tag_configure("italic", font=("Segoe UI", 11, "italic"))
    conversation.tag_configure("heading", font=("Segoe UI", 13, "bold"), spacing1=6, spacing3=2)
    conversation.tag_configure("code", font=("Consolas", 10), background=BG)
    entry = tk.Entry(row, bg=PANEL, fg=WHITE, insertbackground=WHITE,
                     font=("Segoe UI", 11), relief="flat")
    entry.pack(side="left", fill="x", expand=True, ipady=11)

    def insert_formatted(text, tag=None, index="end"):
        """Insert text (at the end, or at a mark that moves along), showing Maja's Markdown
        as real formatting."""
        if tag != "maja":
            conversation.insert(index, text, tag)
            return
        for piece, styles in markdown_runs(text):
            conversation.insert(index, piece, ("maja", *styles))

    def append(speaker_name, text, tag=None):
        conversation.configure(state="normal")
        conversation.insert("end", f"{speaker_name}: ", tag)
        insert_formatted(f"{text}\n\n", tag)
        conversation.configure(state="disabled")
        conversation.see("end")

    # Replies are spoken when Voice is on, and always when Matty asked by voice ("Hey Maja").
    asked_by_voice = False

    def speak_replies():
        return maja.setting("speak", False) or asked_by_voice

    def maja_says(text):
        append("Maja", text, "maja")
        if speak_replies():
            speaker.speak(text)

    # While the model writes, its words are added to one "Maja: ..." message as they arrive,
    # and with a neural voice each finished sentence is already spoken. The message lives
    # between two marks, reply_start and reply_end, so other messages that arrive meanwhile
    # (a reminder, a finished job) go after it and are never touched. When the reply is
    # done, only the text between the marks is replaced by the full reply with receipts.
    streaming = False
    streamed = ""

    def show_piece(piece):
        nonlocal streaming, streamed
        conversation.configure(state="normal")
        if not streaming:
            streaming, streamed = True, ""
            conversation.insert("end", "Maja: ", "maja")
            conversation.insert("end", "\n\n")
            conversation.mark_set("reply_start", "end-3c")
            conversation.mark_gravity("reply_start", "left")   # Stays before the reply.
            conversation.mark_set("reply_end", "end-3c")
            conversation.mark_gravity("reply_end", "right")    # Moves along as words are added.
        conversation.insert("reply_end", piece, "maja")
        conversation.configure(state="disabled")
        conversation.see("end")
        streamed += piece
        if speak_replies():
            speaker.feed(piece)

    def finish_reply(text):
        nonlocal streaming
        if not streaming:
            maja_says(text)
            return
        streaming = False
        conversation.configure(state="normal")
        conversation.delete("reply_start", "reply_end")
        insert_formatted(text, "maja", index="reply_end")
        conversation.configure(state="disabled")
        conversation.see("end")
        if speak_replies():
            # The answer itself was fed sentence by sentence; add the receipts after it.
            answer = streamed.strip()
            speaker.flush(text[len(answer):] if text.startswith(answer) else "")

    # Slow work (the AI model, speech recognition) runs on background threads. They hand
    # results back through this queue, because only the main thread may touch the window.
    ui_calls = queue.Queue()

    def run_ui_calls():
        while True:
            try:
                ui_calls.get_nowait()()
            except queue.Empty:
                break
        root.after(40, run_ui_calls)  # Often enough for words to appear smoothly.

    def in_background(work):
        threading.Thread(target=work, daemon=True).start()

    # --- Typing and sending ---------------------------------------------------------
    busy = False

    def idle_status():
        if wake is not None and wake.running:
            return "Listening for \"Hey Maja\" 👂"
        return SUBTITLE

    def set_busy(value, status=None):
        nonlocal busy
        busy = value
        subtitle.configure(text=status or idle_status())
        state = "disabled" if value else "normal"
        send_button.configure(state=state)
        mic_button.configure(state=state)

    def send(event=None, by_voice=False):
        nonlocal asked_by_voice
        message = entry.get().strip()
        frame = camera.frame() if camera is not None else None
        if busy or not (message or frame is not None):
            return
        entry.delete(0, "end")
        asked_by_voice = by_voice
        command, _, name = message.partition(" ")
        if command.lower() in {"voice", "voices"}:
            append("You", message)
            change_voice(name.strip())
            return
        if command.lower() in {"speaker", "speakers"}:
            append("You", message)
            change_output(name.strip())
            return
        if message.lower() in {"new phone key", "change phone key"}:
            append("You", message)
            renew_phone_key()
            return
        # A private calendar link is only ever handled by reply(), never by a job or a photo.
        secret = maja.calendar_link_in(message) is not None
        job = None if secret else JOB_PREFIX.match(message)
        if job or (not secret and message.lower() == "open last job"):
            append("You", message)
            start_job(job.group(1).strip()) if job else open_last_job()
            return
        # With the camera on, the message is about what the camera sees right now.
        photo = photo_for_model(frame) if frame is not None and not secret else None
        append("You 📷" if photo else "You", message or "What do you see?")
        speaker.stop()
        set_busy(True, "Maja is looking…" if photo else "Maja is thinking…")

        def on_text(piece):
            ui_calls.put(lambda: show_piece(piece))

        def think():
            try:
                with maja_lock:
                    if photo:
                        answer = maja.reply_about_photo(message, photo)
                    else:
                        answer = maja.reply(message, on_text=on_text)
            except OSError as error:
                answer = f"I couldn't save that. Please check the folder permissions: {error}"
            ui_calls.put(lambda: (set_busy(False), finish_reply(answer), refresh_panel()))

        in_background(think)

    send_button = tk.Button(row, text="Send", command=send, bg=PINK, fg=BG,
                            font=("Segoe UI", 10, "bold"), relief="flat", padx=17)
    send_button.pack(side="left", padx=(8, 0), ipady=8)
    entry.bind("<Return>", send)

    # --- Voice: the mic button to talk, the speaker button to hear Maja ------------------------------------------
    listening = False

    def toggle_listening():
        nonlocal listening
        if listener is None:
            maja_says("Talking to me needs a few extra packages. In a terminal, run: "
                      "py -m pip install -r requirements.txt, then restart me.")
            return
        if not listening:
            try:
                listener.start()
            except VoiceError as error:
                maja_says(str(error))
                return
            listening = True
            speaker.stop()
            mic_button.configure(text="■", bg=RED)
            send_button.configure(state="disabled")
            subtitle.configure(text="Listening… click ■ when you're done")
            return
        listening = False
        mic_button.configure(text="🎤", bg=PANEL)
        set_busy(True, "Turning your voice into text…")

        def transcribe():
            try:
                text, problem = listener.stop(), None
            except VoiceError as error:
                text, problem = "", str(error)

            def show():
                set_busy(False)
                if problem:
                    maja_says(problem)
                elif not text:
                    subtitle.configure(text="I didn't catch that. Try again, a bit closer to the mic.")
                else:
                    entry.delete(0, "end")
                    entry.insert(0, text)
                    send(by_voice=True)

            ui_calls.put(show)

        in_background(transcribe)

    def toggle_speaking():
        speak = not maja.setting("speak", False)
        maja.change_setting("speak", speak)
        speak_button.configure(text="🔊" if speak else "🔇", bg=PINK if speak else PANEL)
        if not speak:
            speaker.stop()

    mic_button = tk.Button(row, text="🎤", command=toggle_listening, bg=PANEL, fg=WHITE,
                           font=("Segoe UI Emoji", 12), relief="flat", padx=10)
    mic_button.pack(side="left", padx=(8, 0), ipady=3)
    speaking = maja.setting("speak", False)
    speak_button = tk.Button(row, text="🔊" if speaking else "🔇", command=toggle_speaking,
                             bg=PINK if speaking else PANEL, fg=WHITE,
                             font=("Segoe UI Emoji", 12), relief="flat", padx=10)
    if VOICE_OUTPUT_AVAILABLE:
        speak_button.pack(side="left", padx=(8, 0), ipady=3)

    def change_voice(name):
        """'voice' lists the installed voices; 'voice amy' switches to the one matching 'amy'."""
        voices = installed_voices()
        if not voices:
            maja_says("I only have the Windows voice right now. See the README for how to "
                      "download a natural voice into the voices folder.")
            return
        if not name:
            maja_says(f"My voice is {speaker.voice}. Installed voices: {', '.join(voices)}. "
                      "Type 'voice' and a name to switch, for example 'voice amy'.")
            return
        matches = [voice for voice in voices if name.lower() in voice.lower()]
        if len(matches) != 1:
            maja_says(f"I couldn't find exactly one voice matching '{name}'. "
                      f"Installed voices: {', '.join(voices)}.")
            return
        speaker.voice = matches[0]
        maja.change_setting("voice", matches[0])
        append("Maja", f"Okay, this is my new voice: {matches[0]}.", "maja")
        speaker.speak("Hi Matty! This is how I sound now. Do you like it?")

    def change_output(name):
        """'speaker' lists the sound outputs; 'speaker realtek' makes Maja talk through that one."""
        outputs = output_devices()
        if not outputs:
            maja_says("I can only use the Windows default sound output right now.")
            return
        if not name:
            current = speaker.output or "the Windows default"
            maja_says(f"I'm talking through {current}. Sound outputs: {', '.join(outputs)}. "
                      "Type 'speaker' and a name to switch, for example 'speaker realtek', "
                      "or 'speaker default' to follow Windows.")
            return
        if name.lower() == "default":
            speaker.output = None
            maja.change_setting("speaker_output", None)
            append("Maja", "Okay, I'll use the Windows default sound output.", "maja")
            speaker.speak("Can you hear me now?")
            return
        matches = [output for output in outputs if name.lower() in output.lower()]
        if len(matches) != 1:
            maja_says(f"I couldn't find exactly one sound output matching '{name}'. "
                      f"Sound outputs: {', '.join(outputs)}.")
            return
        speaker.output = matches[0]
        maja.change_setting("speaker_output", matches[0])
        append("Maja", f"Okay, I'll talk through {matches[0]}.", "maja")
        speaker.speak("Hi Matty! Can you hear me now?")

    # --- "Hey Maja": the ear button listens hands-free, only while it's turned on --------
    wake = None

    def heard_wake_word():
        def show():
            speaker.stop()
            subtitle.configure(text="Yes? I'm listening... 👂")
            in_background(chime)
        ui_calls.put(show)

    def heard_message(text):
        def show():
            if busy:
                return
            entry.delete(0, "end")
            entry.insert(0, text)
            send(by_voice=True)
        ui_calls.put(show)

    def chime():
        if NEURAL_VOICE_AVAILABLE:  # Needs numpy and sounddevice, like the neural voice.
            import numpy as np
            import sounddevice as sd
            t = np.linspace(0, 0.18, int(16000 * 0.18), endpoint=False)
            tone = 0.15 * np.sin(2 * np.pi * 880 * t) * np.exp(-12 * t)
            sd.play(tone.astype(np.float32), 16000, device=output_index(speaker.output))

    def toggle_wake():
        nonlocal wake
        if listener is None:
            maja_says("Listening for 'Hey Maja' needs a few extra packages. In a terminal, run: "
                      "py -m pip install -r requirements.txt, then restart me.")
            return
        if wake is not None and wake.running:
            wake.stop()
            maja.change_setting("wake", False)
            wake_button.configure(bg=PANEL)
            subtitle.configure(text=idle_status())
            return
        # Pause while Maja talks (so she doesn't hear herself), while she's busy and while
        # the mic button is recording.
        wake = WakeListener(listener, heard_wake_word, heard_message,
                            paused=lambda: busy or speaker.speaking or listener.recording)
        try:
            wake.start()
        except VoiceError as error:
            maja_says(str(error))
            return
        maja.change_setting("wake", True)
        wake_button.configure(bg=PINK)
        subtitle.configure(text=idle_status())

    wake_button = tk.Button(row, text="👂", command=toggle_wake, bg=PANEL, fg=WHITE,
                            font=("Segoe UI Emoji", 12), relief="flat", padx=10)
    if listener is not None:
        wake_button.pack(side="left", padx=(8, 0), ipady=3)

    # --- Documents: the folder button opens the folder; new files are read when Maja starts ---------------
    def open_documents():
        DOCUMENTS.mkdir(exist_ok=True)
        os.startfile(DOCUMENTS)
        maja_says("Put PDFs, .txt or .md files in this folder, then type 'update documents' "
                  "and ask me about them. 📚")

    if os.name == "nt":
        tk.Button(row, text="📂", command=open_documents, bg=PANEL, fg=WHITE,
                  font=("Segoe UI Emoji", 12), relief="flat", padx=10).pack(side="left", padx=(8, 0), ipady=3)

    # --- Camera: the camera button turns it on with a live preview; sending then includes a photo ---------
    camera_frame = tk.Frame(root, bg=BG)
    camera_label = tk.Label(camera_frame, text="● Camera on — your next message includes a photo",
                            font=("Segoe UI", 9, "bold"), bg=BG, fg=RED)
    camera_label.pack(anchor="w")
    camera_preview = tk.Label(camera_frame, bg=BG)
    camera_preview.pack(anchor="w", pady=(4, 0))
    preview_image = None

    def update_preview():
        nonlocal preview_image
        if camera is None or not camera.is_on:
            return
        frame = camera.frame()
        if frame is not None:
            preview_image = tk.PhotoImage(data=preview_png(frame))
            camera_preview.configure(image=preview_image)
        root.after(80, update_preview)

    def toggle_camera():
        if camera is None:
            maja_says("The camera needs an extra package. In a terminal, run: "
                      "py -m pip install -r requirements.txt, then restart me.")
            return
        if camera.is_on:
            camera.turn_off()
            camera_frame.pack_forget()
            camera_button.configure(bg=PANEL)
            subtitle.configure(text=SUBTITLE)
            return
        try:
            camera.turn_on()
        except CameraError as error:
            maja_says(str(error))
            return
        camera_frame.pack(side="bottom", before=conversation, anchor="w", padx=20, pady=(0, 10))
        camera_button.configure(bg=RED)
        subtitle.configure(text="Camera on 📷 Ask me something, like 'what am I holding?'")
        update_preview()

        def load_vision_model():
            # The graphics card can't hold both models, so the vision model is loaded
            # now, while Matty lines up the photo, instead of after pressing Send.
            try:
                brain.warm_up(brain.vision_model)
            except BrainError:
                pass  # Shown when Matty sends the photo.

        in_background(load_vision_model)

    camera_button = tk.Button(row, text="📷", command=toggle_camera, bg=PANEL, fg=WHITE,
                              font=("Segoe UI Emoji", 12), relief="flat", padx=10)
    camera_button.pack(side="left", padx=(8, 0), ipady=3)

    # --- Phone: the phone button turns on a small web server and shows a QR code to scan ------------------
    phone = None

    def show_phone_message(message, reply):
        ui_calls.put(lambda: (append("You (📱)", message), append("Maja", reply, "maja")))

    def show_qr(link, anywhere=False):
        window = tk.Toplevel(root, bg=BG)
        window.title("Maja on your phone 📱")
        tk.Label(window, text="Scan with your phone's camera", font=("Segoe UI", 13, "bold"),
                 bg=BG, fg=PINK).pack(padx=20, pady=(16, 8))
        code = qrcode.QRCode(border=2)
        code.add_data(link)
        matrix = code.get_matrix()
        cell = max(3, 260 // len(matrix))
        canvas = tk.Canvas(window, width=len(matrix) * cell, height=len(matrix) * cell,
                           bg="white", highlightthickness=0)
        for y, line in enumerate(matrix):
            for x, dark in enumerate(line):
                if dark:
                    canvas.create_rectangle(x * cell, y * cell, (x + 1) * cell, (y + 1) * cell,
                                            fill="black", width=0)
        canvas.pack(padx=20)
        where = ("Works at home and away, through Tailscale\n(the phone needs the Tailscale app, "
                 "signed in to the same account)." if anywhere else
                 "Your phone must be on the same Wi-Fi.\nTo use Maja away from home too, install "
                 "Tailscale on this computer and the phone (see README).")
        tk.Label(window, text=f"{where}\nIf Windows asks about the firewall, allow Python on private "
                 "networks.\nThe link contains your secret key, so don't share it.",
                 font=("Segoe UI", 9), bg=BG, fg=WHITE, justify="center").pack(padx=20, pady=12)

    def renew_phone_key():
        """A new secret key: phones with the old link (or anyone who saw it) are locked out."""
        maja.change_setting("phone_key", new_key())
        if phone is not None:
            toggle_phone()  # Off...
            toggle_phone()  # ...and on again with the new key, which shows a new QR code.
            maja_says("🔑 New phone key! Scan the new QR code on your phone; the old link no longer works.")
        else:
            maja_says("🔑 New phone key! Old phone links no longer work. Turn on 📱 to get the new QR code.")

    def toggle_phone():
        nonlocal phone
        if not SERVER_AVAILABLE or qrcode is None:
            maja_says("Phone access needs a few extra packages. In a terminal, run: "
                      "py -m pip install -r requirements.txt, then restart me.")
            return
        if phone is not None:
            phone.stop()
            phone = None
            phone_button.configure(bg=PANEL)
            maja_says("Phone access is off. 📱")
            return
        key = maja.setting("phone_key")
        if not key:
            key = new_key()
            maja.change_setting("phone_key", key)
        phone = PhoneServer(maja, maja_lock, key, show_phone_message, state=current_state)
        try:
            phone.start()
        except OSError as error:
            phone = None
            maja_says(f"I couldn't start phone access: {error}")
            return
        phone_button.configure(bg=PINK)
        links = phone.links()
        where = "from anywhere, through Tailscale" if links["anywhere"] else "on the same Wi-Fi"
        maja_says(f"Phone access is on! 📱 Scan the QR code with your phone (works {where}). "
                  "Click 📱 again to turn it off.")
        show_qr(links["anywhere"] or links["home"], anywhere=bool(links["anywhere"]))
        maja_says("🤖 Maja's face for an old phone or tablet (open it there, then tap for full "
                  f"screen): {phone.face_link()}")

    def current_state():
        """What Maja is doing, for her face page and a future robot body."""
        if listening or (wake is not None and wake.awake):
            return "listening"
        if speaker.speaking:
            return "speaking"
        if busy:
            return "thinking"
        return "idle"

    phone_button = tk.Button(row, text="📱", command=toggle_phone, bg=PANEL, fg=WHITE,
                             font=("Segoe UI Emoji", 12), relief="flat", padx=10)
    phone_button.pack(side="left", padx=(8, 0), ipady=3)

    # --- Task panel: tick off or delete tasks with the mouse ------------------------------
    shown_tasks = None  # What the panel shows now, so it's only rebuilt when that changes.
    MAX_PANEL_TASKS = 12
    MAX_PANEL_EVENTS = 6
    TODAY_REFRESH_SECONDS = 30 * 60  # Calendars are downloaded at most this often anyway.
    # Today's calendar events for the panel. They're read in the background, because
    # downloading several calendars can take a while and the window must not freeze.
    today_view = {"day": None, "calendars": None, "events": [], "unreadable": [], "error": "",
                  "loaded": 0.0}
    loading_today = False

    def calendars_now():
        return maja.agenda.calendars if maja.agenda is not None else []

    def today_is_stale():
        return (today_view["day"] != date.today() or today_view["calendars"] != calendars_now()
                or time.monotonic() - today_view["loaded"] > TODAY_REFRESH_SECONDS)

    def load_today():
        nonlocal loading_today
        if loading_today:
            return
        day, calendars = date.today(), calendars_now()
        if not calendars:
            today_view.update(day=day, calendars=calendars, events=[], unreadable=[], error="",
                              loaded=time.monotonic())
            refresh_tasks()
            return
        loading_today = True

        def work():
            try:
                events, unreadable = maja.agenda.day_with_status(day)
                result = {"events": events, "unreadable": unreadable, "error": ""}
            except Exception as error:  # Never let the panel take the window down.
                message = str(error) if isinstance(error, AgendaError) else "I couldn't read your calendar right now."
                if today_view["day"] == day and today_view["events"]:
                    # Keep what was shown before, and say it may be out of date.
                    result = {"events": today_view["events"], "unreadable": today_view["unreadable"],
                              "error": "Couldn't update your calendar, showing what I had."}
                else:
                    result = {"events": [], "unreadable": [], "error": message}

            def show():
                nonlocal loading_today
                loading_today = False
                today_view.update(day=day, calendars=calendars, loaded=time.monotonic(), **result)
                refresh_tasks()

            ui_calls.put(show)

        in_background(work)

    def refresh_panel():
        if today_is_stale():
            load_today()
        refresh_tasks()

    def show_today(now):
        """The calendar part of the panel. Ended events are grey, not ticked off: time
        passing doesn't mean they were done."""
        calendars = calendars_now()
        tk.Label(task_panel, text="📅 Today", font=("Segoe UI", 12, "bold"),
                 bg=PANEL, fg=PINK, anchor="w").pack(fill="x", padx=12, pady=(12, 6))

        def note(text, color=GREY):
            tk.Label(task_panel, text=text, font=("Segoe UI", 9), bg=PANEL, fg=color,
                     wraplength=240, justify="left", anchor="w").pack(fill="x", padx=12)

        if today_view["day"] != now.date():
            note("Reading your calendar…")
            return
        events = today_view["events"]
        ended = [not event["all_day"] and event["end"] <= now for event in events]
        shown = list(zip(events, ended))
        if len(shown) > MAX_PANEL_EVENTS and any(ended):
            # Not enough room: what's still coming matters more than what's over.
            note(f"✓ {sum(ended)} earlier today")
            shown = [(event, False) for event, done in shown if not done]
        if not events and not today_view["error"]:
            note("Nothing on your calendar today.", WHITE)
        for event, done in shown[:MAX_PANEL_EVENTS]:
            text = describe_event(event, show_calendar=len(calendars) > 1, today=now.date())
            tk.Label(task_panel, text=text, font=("Segoe UI", 10), bg=PANEL,
                     fg=GREY if done else WHITE, wraplength=240, justify="left",
                     anchor="w").pack(fill="x", padx=12, pady=1)
        if len(shown) > MAX_PANEL_EVENTS:
            note(f"... and {len(shown) - MAX_PANEL_EVENTS} more ('calendar')")
        if today_view["unreadable"]:
            note(f"(I couldn't read {' and '.join(today_view['unreadable'])} right now.)")
        if today_view["error"]:
            note(today_view["error"])

    def run_command(command):
        # Clicking in the panel works like typing the command, so Maja confirms it in the chat.
        entry.delete(0, "end")
        entry.insert(0, command)
        send()

    def refresh_tasks(force=False):
        nonlocal shown_tasks
        tasks = [(number, task) for number, task in enumerate(maja.data["tasks"], 1) if not task["done"]]
        schedules = list(enumerate(maja.data.get("schedules", []), 1))
        now = datetime.now()
        with_calendar = bool(calendars_now())
        calendar_state = [today_view["day"], today_view["events"], today_view["unreadable"],
                          today_view["error"], [not e["all_day"] and e["end"] <= now for e in today_view["events"]],
                          now.date()] if with_calendar else None
        snapshot = json.dumps([tasks, schedules, calendar_state], sort_keys=True, default=str)
        if snapshot == shown_tasks and not force:
            return
        shown_tasks = snapshot
        for child in task_panel.winfo_children():
            child.destroy()
        if with_calendar:
            show_today(now)
        tk.Label(task_panel, text=f"📋 Tasks ({len(tasks)})", font=("Segoe UI", 12, "bold"),
                 bg=PANEL, fg=PINK, anchor="w").pack(fill="x", padx=12, pady=(14 if with_calendar else 12, 6))
        if not tasks:
            tk.Label(task_panel, text="No open tasks. Say something like 'remind me to call "
                     "mom tomorrow at 5'.", font=("Segoe UI", 9), bg=PANEL, fg=WHITE,
                     wraplength=230, justify="left", anchor="w").pack(fill="x", padx=12)
        for number, task in tasks[:MAX_PANEL_TASKS]:
            line = tk.Frame(task_panel, bg=PANEL)
            line.pack(fill="x", padx=8, pady=2)
            tk.Button(line, text="○", command=lambda n=number: run_command(f"finish task {n}"),
                      bg=PANEL, fg=PINK, activebackground=BG, relief="flat", bd=0,
                      font=("Segoe UI", 12), cursor="hand2").pack(side="left", anchor="n")
            tk.Button(line, text="✕", command=lambda n=number: run_command(f"delete task {n}"),
                      bg=PANEL, fg=GREY, activebackground=BG, relief="flat", bd=0,
                      font=("Segoe UI", 9), cursor="hand2").pack(side="right", anchor="n")
            tk.Label(line, text=task_label(task), font=("Segoe UI", 10), bg=PANEL, fg=WHITE,
                     wraplength=180, justify="left", anchor="w").pack(side="left", fill="x", padx=(4, 0))
        if len(tasks) > MAX_PANEL_TASKS:
            tk.Label(task_panel, text=f"... and {len(tasks) - MAX_PANEL_TASKS} more ('show tasks')",
                     font=("Segoe UI", 9), bg=PANEL, fg=GREY, anchor="w").pack(fill="x", padx=12)
        if schedules:
            tk.Label(task_panel, text="🔁 Scheduled jobs", font=("Segoe UI", 11, "bold"),
                     bg=PANEL, fg=PINK, anchor="w").pack(fill="x", padx=12, pady=(14, 4))
            for number, schedule in schedules:
                line = tk.Frame(task_panel, bg=PANEL)
                line.pack(fill="x", padx=8, pady=2)
                tk.Button(line, text="✕", command=lambda n=number: run_command(f"delete schedule {n}"),
                          bg=PANEL, fg=GREY, activebackground=BG, relief="flat", bd=0,
                          font=("Segoe UI", 9), cursor="hand2").pack(side="right", anchor="n")
                tk.Label(line, text=f"{schedule['task']}\n{REPEAT_LABELS[schedule['repeat']]}, "
                         f"next {describe_due(schedule['next'])}", font=("Segoe UI", 9),
                         bg=PANEL, fg=WHITE, wraplength=210, justify="left",
                         anchor="w").pack(side="left", fill="x", padx=(6, 0))

    def toggle_task_panel():
        show = not task_panel.winfo_ismapped()
        if show:
            task_panel.pack(side="right", fill="y", padx=(0, 20), pady=(0, 12), before=conversation)
            refresh_tasks(force=True)
            refresh_panel()
        else:
            task_panel.pack_forget()
        maja.change_setting("task_panel", show)

    tk.Button(row, text="📋", command=toggle_task_panel, bg=PANEL, fg=WHITE,
              font=("Segoe UI Emoji", 12), relief="flat", padx=10).pack(side="left", padx=(8, 0), ipady=3)

    # --- Jobs: "job: ..." runs a bigger task in the background (see jobs.py) ----------------
    jobs = JobRunner(maja, DATA / "jobs")

    def start_job(task, scheduled=False):
        repeat = None if scheduled else guess_repeat(task)
        if repeat:
            # "job: every Monday at 8, plan my week" is saved and run at those times.
            first = first_due(task, repeat)
            what = SCHEDULE_WORDS.sub("", task, count=1).strip() or task
            maja.add_schedule(what, repeat, first)
            maja_says(f"🔁 Scheduled: {what} ({REPEAT_LABELS[repeat]}, first time "
                      f"{describe_due(first.strftime(DUE_FORMAT))}). I'll do it on my own as long "
                      "as I'm running, so 'start with windows' helps. Type 'schedules' to see or "
                      "delete it.")
            return
        who = "Claude" if jobs.uses_cloud() else "my local model"
        if scheduled:
            maja_says(f"🔁 Time for a scheduled job: {task}. I'm working on it with {who}.")
        else:
            maja_says(f"🛠️ Okay, I'm starting that job with {who}. It takes a few minutes; you can "
                      "keep talking to me meanwhile, and I'll tell you when it's done.")

        def step(text):
            ui_calls.put(lambda: subtitle.configure(text=f"🛠️ Job: {text}"))

        def done(summary):
            def show():
                subtitle.configure(text=idle_status())
                maja_says(summary)
            ui_calls.put(show)
            in_background(lambda: notify("Maja 🛠️ Job done", task[:100]))

        jobs.start(task, step, done)

    def open_last_job():
        report = jobs.last_report()
        if report is None:
            maja_says("I haven't finished any jobs yet. Start one with 'job:' and the task.")
        else:
            os.startfile(report)
            maja_says(f"I opened {report.name}.")

    # --- Think harder: the brain button sends the next message to Claude --------------------
    def think_harder():
        # It only adds "think: " in front, so Matty sees before sending that it goes online.
        text = entry.get()
        if not text.lower().startswith("think:"):
            entry.insert(0, "think: ")
        entry.focus_set()
        entry.icursor("end")

    if maja.cloud is not None:
        tk.Button(row, text="🧠", command=think_harder, bg=PANEL, fg=WHITE,
                  font=("Segoe UI Emoji", 12), relief="flat", padx=10).pack(side="left", padx=(8, 0), ipady=3)

    # --- Reminders ---------------------------------------------------------------------
    def check_reminders():
        # Skip this round if Maja is busy replying (here or to the phone); try again soon.
        if maja_lock.acquire(blocking=False):
            try:
                due = maja.due_reminders()
            finally:
                maja_lock.release()
            for task in due:
                maja_says(f"⏰ Reminder: {task['text']} (due {describe_due(task['due'])})")
                in_background(lambda text=task_label(task): notify("Maja ⏰ Reminder", text))
        if not busy and maja.briefing_due():
            show_briefing()
        if not jobs.running:
            # One job at a time. Others that are due stay due and start one by one, each
            # as soon as the job before it is done.
            for schedule in maja.due_schedules(limit=1):
                start_job(schedule["task"], scheduled=True)
        if task_panel.winfo_ismapped():
            refresh_panel()  # Reminders, scheduled jobs and the clock move things on.
        root.after(REMINDER_CHECK_MS, check_reminders)

    # --- Briefing: once a day (from 5 am), or when Matty types 'briefing' ----------------
    def show_briefing():
        set_busy(True, "Maja is looking at your day...")

        def prepare():
            with maja_lock:
                text = maja.morning_briefing()
            ui_calls.put(lambda: (set_busy(False), maja_says(text)))

        in_background(prepare)

    # --- Start ---------------------------------------------------------------------------
    for past in maja.history:
        if past["role"] == "user":
            append("You", past["content"])
        else:
            append("Maja", past["content"], "maja")
    if maja.history:
        append("Maja", "Welcome back, Matty! Type 'new chat' anytime for a fresh start. 💜", "maja")
    else:
        append("Maja", "Hi Matty! Type or press 🎤 to talk to me, or type 'help' to see what I can do. 💜", "maja")
    entry.focus_set()

    def warm_up():
        try:
            brain.warm_up()
        except BrainError:
            pass  # The real error message is shown when Matty sends a message.
        if listener is not None:
            try:
                listener.load()
            except VoiceError:
                pass  # Shown when Matty presses the mic button.
        try:
            speaker.load()  # The neural voice takes a few seconds to load the first time.
        except Exception:
            pass  # Maja falls back to the Windows voice.

    def read_documents():
        # Runs alongside warm_up(), so documents are ready without waiting for the models.
        try:
            report = library.update()
        except (BrainError, LibraryError):
            return  # Shown when Matty types 'update documents'.
        if any(report.values()):
            summary = describe_update(report)
            ui_calls.put(lambda: maja_says("I looked through your documents folder:\n" + summary))

    def fill_memory_once():
        # The first time, the recent chat (from before long-term memory existed) is saved.
        if maja.memory is None or maja.memory.count() > 0:
            return
        generation = maja.memory.generation  # Stops if Matty says 'forget chats' meanwhile.
        history = list(maja.history)
        for question, answer in zip(history, history[1:]):
            if question["role"] == "user" and answer["role"] == "assistant":
                try:
                    if not maja.memory.remember(question["content"], answer["content"],
                                                generation=generation):
                        return
                except Exception:
                    return  # Not important enough to bother Matty about.

    in_background(warm_up)
    in_background(fill_memory_once)
    if library is not None:
        in_background(read_documents)
    root.after(100, run_ui_calls)
    root.after(1000, check_reminders)
    refresh_tasks(force=True)
    if task_panel.winfo_ismapped():
        load_today()
    if maja.setting("wake", False):
        root.after(500, toggle_wake)  # It was on last time, so it stays on (button shows it).

    def close():
        speaker.stop()
        if wake is not None:
            wake.stop()
        if camera is not None:
            camera.turn_off()
        if phone is not None:
            phone.stop()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", close)
    if "--minimized" in sys.argv:  # Started with Windows: wait quietly in the taskbar.
        root.iconify()
    root.mainloop()


if __name__ == "__main__":
    main()
