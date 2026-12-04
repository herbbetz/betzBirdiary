'''
- Captures still images continuously to a RAM disk, rotating between a set number of image files.
- Monitors a FIFO pipe (ramdisk/birdpipe) for incoming weight data from a child process.
- Uses multiprocessing for sensor input (balance).
- Uses a custom messaging/logging system (msgBird) and local config files.
When weight data is received:
- It switches to video mode.
- Records a short H264 video (using a memory buffer).
- Loads a predefined audio sample.
- Packs this with metadata (weight, timestamp, etc.).
- Sends it via an HTTP POST request to remote birdiary server.
- Falls back to saving locally if upload fails.
'''
import os
import subprocess
import sys
import signal # else `finally` not executed on SIGTERM
from datetime import datetime
import time
import json
import requests
import multiprocessing
import io
import numpy as np
# for LiveLogger:
import urllib.parse
import urllib.error
import urllib.request

from picamera2 import Picamera2
from picamera2.encoders import H264Encoder, Quality
from picamera2.outputs import FileOutput, CircularOutput
import libcamera
from libcamera import controls
import importlib.metadata # only for picamera2 version printing, because there is no 'picamera2.__version__'

import msgBird as ms
from sharedBird import fifoExists, getTestmode, write_gallery, write_binVideo
from configBird3 import serverUrl, boxId, vidsize, losize, luxThreshold, luxLimit, focus, upmaxcnt, recordstep, videodurate, hflip_val, vflip_val, sun, birdpath, update_config_json

testmode = False # define outside any block ('if __name__ == "__main__":' also is a block) and use 'global testmode' in all functions, that write to it (only main()), but not in the ones that only read it.
localsave = False # if True, do not upload to server, but save locally in /keep and /keep/gallery.js

daylight_time = [9, 15] # 9:00 to 15:00, do not set luxcategory=5 during this time
sunrise = sun[1] # from configBird3.py
sunset = sun[2] # from configBird3.py

def setFocus(picam, focus_value, is_v3) -> None:
    # focus in cm = 100 / focus value (= LensPosition in dioptres), e.g. 100/20=5cm
    if not is_v3: # fixed-focus sensor, e.g. ov5647 (cam v1)
        ms.setFocus(-1) # -1 means "no focus control"
        ms.log("Camera has no autofocus, focus ignored")
        return
    if focus_value > 0:
        picam.set_controls({"AfMode": controls.AfModeEnum.Manual, "LensPosition": focus_value})
        ms.log(f"Manual focus {(100 / focus_value):.2f} cm (LensPosition={focus_value})")
    else:
        picam.set_controls({"AfMode": controls.AfModeEnum.Continuous})
        ms.log("Continuous autofocus enabled")

def setDaylightTime() -> None:
    global daylight_time
    offset = 1 # hour
    start_hour = int(sunrise.split(":")[0])
    end_hour = int(sunset.split(":")[0])
    daylight_time = [start_hour + offset, end_hour - offset]

def readable_cam_time() -> str:
    return datetime.now().strftime("%H:%M:%S")

def write_video_metadata(videoUrlStr: str, weight: float) -> None:
    metadata_file = os.path.join(birdpath["ramdisk"], f"{videoUrlStr}.txt")
    with open(metadata_file, "w") as f:
        f.write(f"{weight} grams\n")

### Recorders
class CamRecorder:
    def __init__(self) -> None:
        self.file = os.path.join(
            birdpath["ramdisk"],
            "cam_event.csv"
        )
        self._write_header()

    def _write_header(self) -> None:
        with open(self.file, "w") as f:
            f.write("date,weight,event\n")

    def log(self, weight: float, event: str) -> None:
        with open(self.file, "a", buffering=1) as f:
            f.write(
                f"{readable_cam_time()},"
                f"{weight:.2f},"
                f"cam_{event}\n"
            )

class LiveLogger:
    def __init__(self) -> None:
        self.url = "http://127.0.0.1:8080/luxsignal/update" # absolute URL, only the browser can access "/luxsignal/update"
        self.timeout = 0.2

    def log(self, sample) -> None:
        query = urllib.parse.urlencode({
            "t": time.monotonic(),
            "metalux": sample['metaLux'],
            "luxcategory": sample['luxcategory'],
        })

        request = urllib.request.Request(
            f"{self.url}?{query}",
            method="GET"
        )

        try:
            with urllib.request.urlopen(
                request,
                timeout=self.timeout
            ):
                pass
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError
        ):
            pass

class NullRecorder:
    def __init__(self) -> None:
        pass
    def log(self, *args, **kwargs) -> None:
        pass
###

def capture_img(picam, dest):
    tmp_dest = dest + ".tmp"
    picam.capture_file(tmp_dest, name="lores", format="jpeg") # lores YUV420 and jpeg were not compatible (error: Buffer has wrong number of dimensions (expected 2, got 3))
    os.replace(tmp_dest, dest)
    # if testmode: ms.log(f"Captured still to {dest}")

def whitebalance(picam):
    # Enable AWB to get correct gains
    picam.set_controls({"AwbEnable": True})
    time.sleep(1.5)
    gains = tuple(round(g, 2) for g in picam.capture_metadata()["ColourGains"])
    camsetting = {
        "AwbEnable": False,
        "ColourGains": gains
    }
    picam.set_controls(camsetting)


def get_brightness(picam, now):
    # frame = picam.capture_array(name="main")
    # if testmode: ms.log(f"frame shape in brightness calc: {frame.shape}")
    # avg_brightness = round(np.mean(frame[:, :, 0]))
    metadata = picam.capture_metadata()
    # luxdata = metadata.copy()
    metalux = round(metadata.get("Lux", 0)) # metadata["Lux"], metadata.get("Lux", None)
    exposure = round(metadata.get("ExposureTime", 0))
    gain = round(metadata.get("AnalogueGain", 0))
    luxdata = {
        "date": f"{now.year:04d}:{now.month:02d}:{now.day:02d}:{now.hour:02d}:{now.minute:02d}", # key "date" like for dhtBird protocol
        "metaLux": metalux,
        "exposure": exposure,
        "gain": gain
    }

    if metalux < luxThreshold[0]: # luxThreshold is a list from config.json
        luxcategory = 1 # dark
    elif metalux < luxThreshold[1]:
        luxcategory = 2 # dim
    elif metalux < luxThreshold[2]:
        luxcategory = 3 # normal
    else:
        luxcategory = 4 # bright
    # check for over-/under-expo:
    # luxLimit = [500,10000] in config.json
    # expoScore = gain * exposure ? beware: high expoScore is low metaLux
    # luxcategory > 4 leads to standby in ms.setLux() and ms.getAnyStandby()
    if metalux < luxLimit[0]:
        luxcategory = 5 # too dark
    elif metalux > luxLimit[1]:
        luxcategory = 6 # too bright

    # luxlabel = ["undef", "dark", "dim", "normal", "bright", "too dark", "too bright"]

    luxdata["luxcategory"] = luxcategory
    # do not set luxcategory=5 during daylight_time
    if now.hour < daylight_time[0] or now.hour >= daylight_time[1]:
        ms.setLux(luxcategory)            # night: report real category, incl. 5 (too dark) for standby
    elif luxcategory != 5:
        ms.setLux(luxcategory)            # day: suppress spurious "too dark" readings

    # if light_level != set_brightness.last_light_level: -> ms.set*() is cached and only updated if changed.
    # ms.setLuxRaw(f'{metalux} at {luxdata["timestamp"]}, gain {gain}/ expo {exposure}')
    ms.setLuxRaw(f'Lux {metalux}/ gain {gain}/ expo {exposure}') # format for desktop widgets.py
    if now.minute % 15 == 0 or get_brightness.last_logged_minute == -1: # log every 15 minutes or at first call
        if now.minute != get_brightness.last_logged_minute:
            get_brightness.last_logged_minute = now.minute
            whitebalance(picam)
            luxProtocol(luxdata)
            if luxcategory > 4:
                ms.log(f"stdby /resetting camera due to extreme metalux {metalux} at {now}")
                picam.set_controls({'ExposureTime': 0, 'AnalogueGain': 1.5}) # 0 means "AeEnable resets exposure according to preselected gain", see https://github.com/raspberrypi/picamera2/issues/1305
                time.sleep(0.5)

    return luxdata # for LiveLogger
get_brightness.last_logged_minute = -1 #static var

def luxProtocol(lData):
    camdatafile = f"{birdpath['appdir']}/camdata/camdata.json" # not suited for ramdisk/ to spare SD card, because data of several days/sessions
    data = []
    maxdata = 100
    if os.path.exists(camdatafile):
        with open(camdatafile, "r") as infile:
            try:
                data = json.load(infile)
            except json.JSONDecodeError:
                ms.log(f"Error decoding JSON from {camdatafile}")
                pass

        data.append(lData)
        if len(data) > maxdata:
            data = data[-maxdata:]

        with open(camdatafile, "w") as outfile:
            json.dump(data, outfile, indent=2)

def stills_lux(picam, oldimg, liveLogger):
    dirName = birdpath['ramdisk']
    maxOldImg = 3
    now = datetime.now()
    timestamp = int(now.timestamp() * 1000)
    imgName = f"{dirName}/{timestamp}.jpg"
    capture_img(picam, imgName)
    ms.setImgCnt(timestamp)
    oldimg.append(imgName)
    if len(oldimg) > maxOldImg:
        oldest = oldimg.pop(0)
        if os.path.exists(oldest): os.remove(oldest)

    luxData=get_brightness(picam, now)
    liveLogger.log(luxData)

def files_payload_size(files):
    json_str = files["json"][1]          # str
    audio_bytes = files["audioKey"][1]   # bytes
    video_bytes = files["videoKey"][1]   # bytes

    return (
        len(json_str.encode("utf-8")) +
        len(audio_bytes) +
        len(video_bytes)
    )

def send_realtime_movement(files):
    uploadFail = True # in case of upload failure save locally
    try:
        ms.log('sending to ' + serverUrl + 'movement/' + boxId)
        starttime = time.perf_counter()
        r = requests.post(serverUrl + 'movement/' + boxId, files=files, timeout=60)
        elapsedtime = time.perf_counter() - starttime
        ms.log('Movement data sent: ' + files['json'][1])
        ms.log('Corresponding movement_id: ' + r.text)

        size_kbytes = files_payload_size(files)/ 1024
        speed_kBps = size_kbytes / elapsedtime # kBps is kiloBytes per sec
        ms.log(f"Upload {size_kbytes:.1f} kB in {elapsedtime:.2f} secs = {speed_kBps:.2f} kB/s")

        if not (200 <= r.status_code < 300):
            ms.log(f'upload failed – HTTP {r.status_code}')
            return uploadFail  # True == "upload failed"
        else:
            uploadFail = False
            return uploadFail
    except requests.RequestException as e:
        ms.log(f"failed movement upload: {e}")
        return uploadFail

def send_movement(circ_output, picam, wght, stop_event, preTrigImg, liveLogger): # first parameter is either circ_output OR picam, the latter in case of no circ_output
    # preTrigImg is oldimg[] from main() and contains e.g. 'ramdisk/1697041234567.jpg'
    if upmaxcnt > 0 and send_movement.vid_cnt >= upmaxcnt: # upmaxcnt=0 means no limit
        ms.log("upload limit reached")
        subprocess.call(f"bash {birdpath['appdir']}/tasmotaDown.sh limitdown", shell=True)
        time.sleep(2)
        return "SND_MV_uplimit"

    ms.log("***movement upload***")
    movementStartDate = datetime.now()
    movementStartStr = str(movementStartDate)

    video_filename = movementStartStr + ".h264"
    audio_filename = movementStartStr + ".wav"
    # send only if acknowlegded by (-1) from hxFiBird (departure) or if AI-classified, else discard after video_ack_timeout
    video_ack = False 
    video_ack_timeout = 120

    # for local review:
    # "ramdisk/daydir" would have to be created first
    daydir = birdpath['ramdisk']
    model = "model"
    # one img is below 20 kB, so enough space on ramdisk
    # maxOldImg = 3 in stills_lux() means with imgMax = 30, there remain 30 - 3 = 27 posttrigger images (daydir/1697041234567.3.jpg ... daydir/1697041234567.29.jpg)
    imgCnt, imgMax = 0, 30 
    videoUrlStr = movementStartStr.replace(":", "").replace(" ", "_")

    # pre-trigger images are captured in the main loop and stored in preTrigImg, which is a list of filenames
    for imgName in preTrigImg:
        oldName = f"{imgName}" # e.g. ramdisk/1697041234567.jpg
        if os.path.exists(oldName):
            newName = f"{daydir}/{videoUrlStr}.{imgCnt}.jpg" 
            os.rename(oldName, newName)
            imgCnt += 1
    preTrigImg.clear()  # empty the renamed list for reuse as oldimg[] in main() and below calling stills_lux() in this function
    # time.perf_counter() is monotonic and only for time diff, time.time() is different and returns seconds.msecs since epoch (1.1.1970)
    # explore capture time for 1 img:
    imgName = f"{daydir}/{videoUrlStr}.{imgCnt}.jpg"
    t0_img = time.perf_counter()
    capture_img(picam, imgName)
    t_cap = time.perf_counter() - t0_img
    imgCnt += 1
    ms.log(f"single img capture time: {t_cap:.3f} sec")

    # for video with circ output (dashcam):
    stop_event.clear()   # ensure clean state
    outmem = io.BytesIO()
    circ_output.fileoutput = outmem
    circ_output.start()
    # instead of 'time.sleep(videodurate)' poll for stop_event from readBalance():
    ms.log(f"video started at {datetime.now()}")
    growth = 1.08
    n = imgMax - imgCnt # remaining images to capture
    allSleep = max(videodurate - n*t_cap, 0.0)
    # distribute allSleep over n intervals in a geometric series with growth factor 'growth', so that the last interval is the longest
    sleep = allSleep * (growth - 1) / (growth**n - 1) if n > 0 else 0.0
    deadline = time.perf_counter() + videodurate
    while time.perf_counter() < deadline:
        # Check for stop signal first
        if stop_event.is_set():
            ms.log("Rec stop by -1 signal")
            time.sleep(1.0)  # record ~1 second extra
            break            # This exits the while loop completely!

        # Handle image capture
        if imgCnt < imgMax:
            imgName = f"{daydir}/{videoUrlStr}.{imgCnt}.jpg"
            capture_img(picam, imgName) # this slows the loop down implicitely
            # ms.log(f"img#{imgCnt} taken at {time.time()}")
            imgCnt += 1
            # record img interval:
            time.sleep(sleep)
            sleep *= growth 
        else:
            # Once 30 images are taken, explicitly drop into a longer, 
            # low-overhead sleep to protect the CPU until the deadline hits
            time.sleep(0.25)
    
    circ_output.stop() 
    outmem.seek(0)
    full_video = outmem.getvalue()
    outmem.close() # free memory advisable?
    '''
    # for video with no circ_output
    posttrigger = io.BytesIO()
    post_file_output = FileOutput(posttrigger)
    post_encoder = H264Encoder()
    picam.start_encoder(post_encoder, post_file_output, quality=Quality.MEDIUM) # picam.start_recording(post_encoder, post_file_output, quality=Quality.MEDIUM)
    start_ns = time.time_ns()
    time.sleep(videodurate)
    picam.stop_encoder() # picam.stop_recording() contains a picam.stop() and therefore will hang following .capture_file() or .capture_metadata()
    posttrigger.seek(0)
    full_video = posttrigger.read()
    '''
    if localsave or wght == 0.0: # testmode 'localsave' activated above or weight 0.0 for snapshot without a bird
        ms.log("Localsave mode: skipping upload")
        ms.log(f"full_video size: {len(full_video)} bytes")
        write_binVideo(movementStartStr, full_video)
        movementData = {
            "start_date": movementStartStr,
            "weight": wght
        }
        write_gallery(movementData) # decision to write to keep/gallery.js for local WebGUI review
        ms.log("Test video saved locally in /keep.")
        subprocess.call(f"bash {birdpath['appdir']}/mdroid.sh VideoOrdered_keepdir", shell=True)
        return "SND_MV_keeplocal"

    # AI-classification:
    # .Popen runs asynchronously, .call does not
    cmd = f"{birdpath['appdir']}/{model}/run_classify.sh {videoUrlStr}"
    ms.log(f"running subprocess: {cmd}")
    subprocess.Popen(
        cmd,
        shell=True,
        stdout=sys.stdout,
        stderr=sys.stderr
    )

    write_video_metadata(videoUrlStr, wght)

    deadline = time.perf_counter() + video_ack_timeout
    while time.perf_counter() < deadline:
        if stop_event.is_set(): # or early video stop from above?
            ms.log("vid_ack -1 signal")
            if ms.getClassified() == 1:
                    video_ack = True
                    ms.log("vid_ack classified")
                    ms.clearClassified()
                    break

        stills_lux(picam, preTrigImg, liveLogger)
        # 2 secs (60 stills in 120 secs) for reduced workload:
        time.sleep(2.0)  # poll for stop_event AND AI-classification set in birdclassify2C.py (run_classify.sh)

    if not video_ack:
        ms.log("video_ack timeout")
        return "SND_MV_noack"


    movementEndDate = datetime.now()

    movementData = {
        "start_date": movementStartStr,
        "end_date": str(movementEndDate),
        "audio": "audioKey",
        "weight": wght,
        "video": "videoKey",
        "environment": {}
    }

    with open("wav/min.wav", "rb") as f:
        audio_data = f.read()
    files = {
        "json": (None, json.dumps(movementData), 'application/json'),
        "audioKey": (audio_filename, audio_data),
        "videoKey": (video_filename, full_video)
    }

    movementStart = movementStartStr.split('.')[0] # remove terminal msecs part
    send_movement.vid_cnt += 1
    ms.setVidCnt(send_movement.vid_cnt)

    upfail = send_realtime_movement(files)
    if upfail:
        write_gallery(movementData)
        write_binVideo(movementData["start_date"], full_video)
        ms.setVidDateStr(f"video#{send_movement.vid_cnt} at {movementStart} kept local")
        subprocess.call(f"bash {birdpath['appdir']}/mdroid.sh VideoUpfail_keepdir", shell=True)
        return "SND_MV_upfail"
    else:
        if upmaxcnt>0: ms.setVidDateStr(f"video#{send_movement.vid_cnt} of {upmaxcnt} at {movementStart}")
        else: ms.setVidDateStr(f"video#{send_movement.vid_cnt} at {movementStart}")
        if send_movement.vid_cnt % recordstep == 0: # send wapp message only on multiples of reportstep
            subprocess.call(f"bash {birdpath['appdir']}/mdroid.sh newVideo{send_movement.vid_cnt}", shell=True)
        else: # call mdroid.sh with 2nd arg 'w', which skips wapp message
            subprocess.call(f"bash {birdpath['appdir']}/mdroid.sh newVideo{send_movement.vid_cnt} w", shell=True)

    return "SND_MV_ok"
send_movement.vid_cnt = 0


def readBalance(bQ, stop_event):
    fifo = birdpath['fifo']
    if not fifoExists(fifo):
        os.mkfifo(fifo)
        ms.log(f"{sys.argv[0]} created {fifo}")

    with open(fifo, 'r') as fp:
        try:
            while True:
                line = fp.readline()
                data = line.strip()
                if data != "":
                    value = float(data)
                    ms.log("fifo rcvd: " + data)
                    if value == -1:
                        stop_event.set()
                    else:
                        bQ.put(float(data))
                else:
                    # If the pipe is empty, yield CPU for a fraction of a second
                    time.sleep(0.1)
        except Exception as e:
            ms.log(f"Exception in readBalance: {e}")

def exitOnSignal(signum, frame):
    sys.exit(0)

def cleanAndExit(child):
    if child.is_alive():
        child.terminate()
        child.join()
    ms.log(f"{sys.argv[0]} exiting {datetime.now()}")
    sys.exit(0) # for Ctrl+C to not output a traceback
    # picam.close() is handled by the 'with' block

def size16x9(height): # exact 16:9 size near the old height; width a multiple of 32, so the height stays even
    width = round(height * 16 / 9 / 32) * 32
    return (width, width * 9 // 16)

def main():
    global testmode, localsave, focus
    ms.init()
    # Check for available camera
    if not Picamera2.global_camera_info():
        ms.log("No camera detected. Exiting.")
        sys.exit(1)

    if len(sys.argv) > 1 and sys.argv[1] == "test":
        testmode = True
        localsave = True
    # from lastdown.json:
    if getTestmode() > 0:
        testmode = True
    if testmode:
        ms.log(f"Testmode of {sys.argv[0]}")
    else:
        ms.log(sys.argv[0])    
    ms.log(f"... starting at {time.ctime()}")
    ms.log(f'picam2 version {importlib.metadata.version("picamera2")}')
    ms.setVidCnt(0)
    ms.emptyVidDateStr()
    # ms.setUpmode(1) # direct upload
    ms.setLux(3) # set luxcategory to normal
    setDaylightTime()

    if testmode:
        camRecorder = CamRecorder()
        liveLogger = LiveLogger()
    else:
        camRecorder = NullRecorder()
        liveLogger = NullRecorder()

    ms.log("Set up balance receive as child process")
    bQueue = multiprocessing.Queue()
    stop_recording_event = multiprocessing.Event() # this can span 2 processes, while a simple boolean flag were only present inside one process
    child1 = multiprocessing.Process(target=readBalance, args=(bQueue, stop_recording_event))
    child1.start()
    camera_transform = libcamera.Transform(hflip=hflip_val, vflip=vflip_val)

    # vidsize, losize for PiCam v1.3 is (800,600)(320,240); v3 (imx708): full-field 2304x1296 mode with exact 16:9 streams, so nothing is cropped (about 66x41 deg)
    with Picamera2() as picam:
        is_v3 = "AfMode" in picam.camera_controls # fixed-focus ov5647 (v1,v2) has no AfMode
        main_size, lores_size, sensor = vidsize, losize, None
        if is_v3: main_size, lores_size, sensor = size16x9(vidsize[1]), size16x9(losize[1]), {"output_size": (2304, 1296), "bit_depth": 10}
        config = picam.create_video_configuration(main={"size": main_size, "format": "RGB888"}, lores={"size": lores_size, "format": "YUV420"}, sensor=sensor, transform=camera_transform)

        # encoder = H264Encoder() in send_movement()
        picam.configure(config)
        time.sleep(0.5)
        picam.start()
        # debug:
        #print(f"ScalerCrop: {picam.capture_metadata()['ScalerCrop']}")

        '''
        # "AnalogueGain" and "ExposureTime" are managed best by picamera2 itself
        camsetting = {
            "AeEnable": False,
            "AnalogueGain": 1.5,
            "ExposureTime": 15000,
            "AwbEnable": False,
            "ColourGains": (1.5, 1.2)
        }
        picam.set_controls(camsetting)
        '''
        now = datetime.now()
        get_brightness(picam, now) # Set initial brightness, also calls whitebalance(picam)
        focus_old = focus
        ms.setFocus(focus)
        setFocus(picam, focus, is_v3)

        # for circular output:
        encoder = H264Encoder() # for no circ_output this is moved into send_movement() and the following 3 lines are omitted
        c_output = CircularOutput()
        picam.start_recording(encoder, c_output, quality=Quality.MEDIUM) # or better picam.start_encoder(...)
        time.sleep(5) # accumulate pretrigger frames

        sleepTime = 1.0
        oldimg = []
        signal.signal(signal.SIGTERM, exitOnSignal)

        try:
            while True:
                if not bQueue.empty():  # child1 process 'readBalance()' fills bQueue after filtering for ms.getAnyStandby()
                    # trigger_ns = time.time_ns() # check for nanosecs till recording, is exaggerated
                    weight = bQueue.get()
                    camRecorder.log(weight, "FIFO")

                    if ms.getAnyStandby() == 1 and weight != 0.0: # let snapshot weight 0.0 bypass standby
                        camRecorder.log(weight, "STDBY")
                        time.sleep(0.2)
                        continue
                    '''
                    # then hxFiBird*.py should not send FIFO anyway:
                    if ms.getScaleready() == 0:
                        camRecorder.log(weight, "SCL_NT_RDY")
                        time.sleep(0.2)
                        continue
                    '''

                    ms.setRecording(1)
                    event = send_movement(
                        c_output,
                        picam,
                        weight,
                        stop_recording_event,
                        oldimg,
                        liveLogger
                    )  # if no circ_output, replace c_output by picam
                    ms.setRecording(0)
                    camRecorder.log(weight, event)

                    while not bQueue.empty():
                        cleared_weight = bQueue.get()
                        camRecorder.log(cleared_weight, "CLR_Q")
                        time.sleep(0.2)

                    metadata = picam.capture_metadata()  # read back from picam, after reset_camera()
                    ms.log(
                        f"sent video with ExposureTime "
                        f"{metadata.get('ExposureTime')} and AnalogueGain "
                        f"{metadata.get('AnalogueGain')}"
                    )

                else:
                    focus = ms.getFocus()
                    if focus != focus_old:
                        focus_old = focus
                        setFocus(picam, focus, is_v3)
                    stills_lux(picam, oldimg, liveLogger) 
                time.sleep(sleepTime)

        except Exception as e:
            ms.log(f"Exception in main loop: {e}")
        finally:
            signal.signal(signal.SIGTERM, signal.SIG_IGN) # don't interrupt saving by another SIGTERM while cleaning up
            if focus > -1:
                update_config_json({"focus": focus})
            cleanAndExit(child1)

if __name__ == "__main__":
    main()
