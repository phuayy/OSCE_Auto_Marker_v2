OSCE AI Marker - portable install
=================================

The app needs no administrator rights, Docker, Git, Node or a separate
Python install. Everything lives in this folder.

On a school or work PC where you are not an administrator: send FOR-IT.txt
to whoever manages the PC. They unzip this folder to C:\OSCE-Marker and
right-click Prepare-PC.cmd > Run as administrator, once. That does every
step that needs an administrator (GPU driver, Visual C++ runtime, long
paths, folder permissions, firewall) and step 2 below, in one go. After
that, skip to step 3. Check-PC.cmd shows what is still missing, no admin
needed.

1. Unzip this folder somewhere you own, with a short path and no special
   characters, for example C:\Users\<you>\OSCE-Marker
   (not Program Files, and not inside OneDrive if you can avoid it).
2. Double-click Install.cmd. It sets up Python and the packages inside
   this folder, then opens app\.env in Notepad:
     WHISPERX_HF_TOKEN  HuggingFace token, needed for speaker diarisation
     NVIDIA_API_KEY     scoring model key (can also be set later in
                        Settings > Provider API keys)
3. Double-click Start.cmd. The app opens at http://127.0.0.1:8787
   Sign in as admin / change-me, then change the password (Account page).
   Close the Start window to stop the app.

Good to know
- The first transcription downloads the speech models (about 3 GB) into
  the models folder here, so that run needs internet. Later runs do not.
- Transcription uses WhisperX. If this bundle was built with Cohere
  Transcribe, it can be chosen in Settings > Transcription; its model is
  downloaded the first time it is used.
- GPU: transcription uses the NVIDIA card if its driver is installed.
  Without it Start.cmd falls back to the CPU, which is much slower.
  Installing a GPU driver needs an administrator: see FOR-IT.txt.
- Speech models are kept in the models folder here, shared by every
  Windows account on this PC.
- If you move this folder, run Install.cmd again before Start.cmd.
- Your data (uploads, results, database) is in app\storage. Back that up.
- Windows may say the .cmd files came from the internet. Choose
  "More info" > "Run anyway", or right-click the zip > Properties >
  Unblock before unzipping.
