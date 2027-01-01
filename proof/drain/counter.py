import hashlib, os, random, sys, time
BUSY = False
SIZE, MIB = 192 << 20, 1 << 20
OUT = "/dev/shm/counter"
t0 = time.monotonic()
try:
    extra, rng = os.getrandom(8, os.GRND_NONBLOCK), "ready"
except BlockingIOError:
    extra, rng = b"", "not-ready"
tag = hashlib.sha256(f"{time.time_ns()} {os.getpid()}".encode() + extra).hexdigest()[:8]
info, failed = f"{tag} 0 started rng={rng}", False


def put(*lines):
    global failed
    print(lines[0], flush=True)
    try:
        with open(OUT + ".new", "w") as f:
            f.write("".join(x + "\n" for x in dict.fromkeys(lines + (info,)) if x))
        os.replace(OUT + ".new", OUT)
    except OSError as e:
        if not failed:
            print(f"{tag} cannot write {OUT}: {e}", file=sys.stderr, flush=True)
        failed = True


put(info)
gen = random.Random(tag)
keep = bytearray(SIZE)
for i in range(0, SIZE, MIB):
    keep[i:i + MIB] = gen.randbytes(MIB)
    if (i + MIB) % (32 * MIB) == 0:
        info = f"{tag} 0 filled {(i + MIB) // MIB}/{SIZE // MIB} MiB at {time.monotonic() - t0:.1f} s rng={rng}"
        put(info)
first = hashlib.sha256(keep).hexdigest()[:16]
info = f"{tag} 0 ready after {time.monotonic() - t0:.1f} s rng={rng}"
spin = bytearray(384 << 20) if BUSY else None
n, k, hashed = 0, 0, None
while True:
    n += 1
    now = hashlib.sha256(keep).hexdigest()[:16] if n % 10 == 0 else "-"
    line = f"{tag} {n} {first} {now}"
    hashed = line if now != "-" else hashed
    put(line, hashed if hashed != line else None)
    end = time.monotonic() + 1
    while BUSY and time.monotonic() < end:
        k = (k + 1) & 255
        for i in range(0, len(spin), 4096):
            spin[i] = k
    time.sleep(max(0.0, end - time.monotonic()))
