#!/usr/bin/env python3
# Check_MK local plugin for Intel GPU monitoring
# Place this file in /usr/lib/check_mk_agent/plugins/ and make it executable

import subprocess
import json
import sys
import os
import time
import threading
from pathlib import Path

# Configuration
PCIE_DEVICE = "0000:00:02.0"
TIMEOUT_SECONDS = 2
GPU_TOP_CMD = "intel_gpu_top"
DEBUG = False  # Set to True to see debug output

def debug_print(msg):
    """Print debug messages to stderr"""
    if DEBUG:
        print(f"DEBUG: {msg}", file=sys.stderr)

def check_command_exists(command):
    """Check if a command exists in PATH"""
    try:
        result = subprocess.run(["which", command], capture_output=True, text=True)
        return result.returncode == 0
    except:
        return False

def run_with_timeout(cmd, timeout):
    """Run command with timeout and return output"""
    output = []
    error = []
    process = None
    
    def target():
        nonlocal process, output, error
        try:
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                universal_newlines=True
            )
            
            # Read output line by line
            for line in process.stdout:
                output.append(line)
                # If we found a complete JSON line, we can stop
                if line.strip().startswith('{') and '"engines"' in line:
                    debug_print(f"Found JSON line: {line[:100]}...")
                    break
            
            # Read any errors
            stderr_output = process.stderr.read()
            if stderr_output:
                error.append(stderr_output)
                
        except Exception as e:
            error.append(str(e))
    
    thread = threading.Thread(target=target)
    thread.daemon = True
    thread.start()
    thread.join(timeout)
    
    if thread.is_alive():
        if process:
            process.terminate()
            thread.join(0.5)
            if thread.is_alive():
                process.kill()
                thread.join(0.5)
        debug_print("Process timed out")
    
    return ''.join(output), ''.join(error)

# replace get_gpu_data() body that runs the command with this
def get_gpu_data():
    device_path = Path(f"/sys/devices/pci0000:00/{PCIE_DEVICE}")
    if not device_path.exists():
        return None, f"PCI device {PCIE_DEVICE} not found"
    if not check_command_exists(GPU_TOP_CMD):
        return None, "intel_gpu_top command not found"

    # use GNU coreutils timeout to stop it cleanly
    cmd = [
        "timeout", "2s",                # hard-stop after 2 seconds
        GPU_TOP_CMD, "-J",
        "-d", f"sys:/sys/devices/pci0000:00/{PCIE_DEVICE}",
    ]
    debug_print(f"Running command: {' '.join(cmd)}")

    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out, err = proc.communicate()  # after timeout kills it, we still get buffers flushed
        if err:
            debug_print(f"stderr: {err.strip()}")
        if not out:
            return None, "No output from intel_gpu_top"

        # Try full-JSON first; if not, extract the last complete { ... } object
        text = out.strip()
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list) and parsed:
                return json.dumps(parsed[-1]), None
            if isinstance(parsed, dict):
                return json.dumps(parsed), None
        except json.JSONDecodeError:
            pass

        obj = _extract_last_json_object(text)
        if obj:
            return obj, None
        return None, "No valid JSON in output"
    except Exception as e:
        return None, f"Error getting GPU data: {e}"

# add this helper once
def _extract_last_json_object(s: str) -> str | None:
    depth = 0
    in_str = False
    esc = False
    start = None
    last = None
    for i, ch in enumerate(s):
        if in_str:
            if esc:
                esc = False
            elif ch == '\\':
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == '{':
                if depth == 0:
                    start = i
                depth += 1
            elif ch == '}':
                if depth:
                    depth -= 1
                    if depth == 0 and start is not None:
                        last = s[start:i+1]
    return last


def parse_gpu_json(json_str):
    """Parse intel_gpu_top JSON into engine % plus freq/power/rc6/interrupts/period."""
    try:
        data = json.loads(json_str)

        # ----- engines -----
        engines = data.get('engines') or data.get('Engines') or data

        def busy(val):
            if isinstance(val, dict):
                for k in ('busy', 'util', 'usage'):
                    if k in val:
                        try: return float(val[k])
                        except (TypeError, ValueError): return 0.0
                return 0.0
            try: return float(val)
            except (TypeError, ValueError): return 0.0

        render = busy(engines.get('Render/3D') if isinstance(engines, dict) else 0)
        blitter = busy(engines.get('Blitter') if isinstance(engines, dict) else 0)
        video = busy(engines.get('Video') if isinstance(engines, dict) else 0)
        video_enhance = busy(engines.get('VideoEnhance') if isinstance(engines, dict) else 0)
        compute = busy(engines.get('Compute') if isinstance(engines, dict) else 0)

        if isinstance(engines, dict):
            for name, val in engines.items():
                lname = str(name).lower()
                if ('render' in lname or 'rcs' in lname or '3d' in lname):
                    render = max(render, busy(val))
                elif ('blit' in lname or 'bcs' in lname):
                    blitter = max(blitter, busy(val))
                elif ('videoenhance' in lname or 'vecs' in lname or 'enhance' in lname):
                    video_enhance = max(video_enhance, busy(val))
                elif ('video' in lname or 'vcs' in lname):
                    video = max(video, busy(val))
                elif 'compute' in lname:
                    compute = max(compute, busy(val))

        active = [v for v in (render, blitter, video, video_enhance, compute) if v > 0]
        overall = sum(active) / len(active) if active else 0.0

        # ----- extras -----
        period = data.get('period', {}) or {}
        duration_ms = float(period.get('duration', 0.0))  # it’s already in ms per your sample

        freq = data.get('frequency', {}) or {}
        freq_req_mhz = float(freq.get('requested', 0.0))
        freq_act_mhz = float(freq.get('actual', 0.0))

        interrupts = data.get('interrupts', {}) or {}
        irq_per_s = float(interrupts.get('count', 0.0))

        rc6 = data.get('rc6', {}) or {}
        rc6_pct = float(rc6.get('value', 0.0))

        power = data.get('power', {}) or {}
        power_gpu_w = float(power.get('GPU', 0.0))
        power_pkg_w = float(power.get('Package', 0.0))

        return {
            # engines
            'overall': round(overall, 2),
            'render': round(render, 2),
            'blitter': round(blitter, 2),
            'video': round(video, 2),
            'video_enhance': round(video_enhance, 2),
            'compute': round(compute, 2),
            # extras
            'duration_ms': round(duration_ms, 3),
            'freq_req_mhz': round(freq_req_mhz, 3),
            'freq_act_mhz': round(freq_act_mhz, 3),
            'irq_per_s': round(irq_per_s, 3),
            'rc6_pct': round(rc6_pct, 3),
            'power_gpu_w': round(power_gpu_w, 6),   # keep more precision if you like
            'power_pkg_w': round(power_pkg_w, 6),
        }
    except Exception as e:
        debug_print(f"Error parsing JSON: {e}")
        debug_print(f"JSON string was: {json_str[:500]}...")
        return None


def determine_status(value, warn_threshold=75, crit_threshold=90):
    """Determine check status based on value and thresholds"""
    if value >= crit_threshold:
        return 2, "CRIT"
    elif value >= warn_threshold:
        return 1, "WARN"
    else:
        return 0, "OK"

def format_checkmk_output(metrics):
    overall = metrics['overall']
    render = metrics['render']
    blitter = metrics['blitter']
    video = metrics['video']
    video_enhance = metrics['video_enhance']

    # extras
    compute = metrics.get('compute', 0.0)
    duration_ms = metrics.get('duration_ms', 0.0)
    freq_req = metrics.get('freq_req_mhz', 0.0)
    freq_act = metrics.get('freq_act_mhz', 0.0)
    irq = metrics.get('irq_per_s', 0.0)
    rc6 = metrics.get('rc6_pct', 0.0)
    p_gpu = metrics.get('power_gpu_w', 0.0)
    p_pkg = metrics.get('power_pkg_w', 0.0)

    status, status_text = determine_status(overall)

    # Main service: add perfdata for the new fields
    print(
        f"{status} Intel_GPU_Usage "
        f"gpu_usage={overall}%;75;90;0;100|"
        f"render={render}%|blitter={blitter}%|video={video}%|video_enhance={video_enhance}%|compute={compute}%|"
        f"freq_req_mhz={freq_req};;;;|freq_act_mhz={freq_act};;;;|"
        f"power_gpu_w={p_gpu};;;;|power_pkg_w={p_pkg};;;;|"
        f"rc6_pct={rc6}%;80;95;0;100|irq_per_s={irq};;;;|sample_ms={duration_ms};;;; "
        f"{status_text} - GPU {overall}% "
        f"(R:{render}% B:{blitter}% V:{video}% VE:{video_enhance}% C:{compute}%, "
        f"Freq {freq_act:.1f}/{freq_req:.1f} MHz, Power GPU {p_gpu:.2f} W / Pkg {p_pkg:.2f} W, "
        f"RC6 {rc6:.1f}%, IRQ {irq:.2f}/s, sample {duration_ms:.0f} ms)"
    )

    # Optional: individual checks (keep as OK informational)
    print(f"0 Intel_GPU_Render render={render}%;75;90;0;100 OK - Render: {render}%")
    print(f"0 Intel_GPU_Blitter blitter={blitter}%;75;90;0;100 OK - Blitter: {blitter}%")
    print(f"0 Intel_GPU_Video video={video}%;75;90;0;100 OK - Video: {video}%")
    print(f"0 Intel_GPU_VideoEnhance video_enhance={video_enhance}%;75;90;0;100 OK - VideoEnhance: {video_enhance}%")
    print(f"0 Intel_GPU_Compute compute={compute}%;75;90;0;100 OK - Compute: {compute}%")
    print(f"0 Intel_GPU_Frequency freq_req_mhz={freq_req};;;;|freq_act_mhz={freq_act};;;; OK - Freq actual {freq_act:.1f} MHz (req {freq_req:.1f})")
    print(f"0 Intel_GPU_Power power_gpu_w={p_gpu};;;;|power_pkg_w={p_pkg};;;; OK - Power GPU {p_gpu:.2f} W / Package {p_pkg:.2f} W")
    print(f"0 Intel_GPU_RC6 rc6_pct={rc6}%;80;95;0;100 OK - RC6 residency {rc6:.1f}%")
    print(f"0 Intel_GPU_Interrupts irq_per_s={irq};;;; OK - IRQ rate {irq:.2f}/s")
    print(f"0 Intel_GPU_Sample sample_ms={duration_ms};;;; OK - Sample duration {duration_ms:.0f} ms")


def main():
    """Main function"""
    # Enable debug if requested via environment variable
    global DEBUG
    DEBUG = os.environ.get('DEBUG', '').lower() in ('1', 'true', 'yes')
    
    # Get GPU data
    json_output, error = get_gpu_data()
    
    if error:
        # Output error as CRITICAL check
        print(f"2 Intel_GPU_Usage - CRIT - {error}")
        sys.exit(0)
    
    # Parse JSON
    metrics = parse_gpu_json(json_output)
    
    if metrics is None:
        print("2 Intel_GPU_Usage - CRIT - Failed to parse GPU data")
        if DEBUG:
            print(f"Raw output was: {json_output[:1000] if json_output else 'None'}", file=sys.stderr)
        sys.exit(0)
    
    # Format and output Check_MK data
    format_checkmk_output(metrics)

if __name__ == "__main__":
    main()
