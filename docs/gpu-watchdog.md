# GPU native-call watchdog

YOLOX GPU initialization, GPU inference, and CPU fallback initialization and
inference have separate deadlines. The watchdog observes the native call
without releasing its inference slot or starting replacement sessions.
Ordinary GPU exceptions still use the existing CPU retry path. CPU-only
inference retains its existing behavior.

When GPU-loss restart protection is enabled, a call that exceeds its deadline
and grace period requests exit code 75. AIO stops the application and shuts
down PostgreSQL before returning the exit code. The independent AIO observer
also detects a native call that prevents Python threads from acquiring the
GIL. A short delay that completes before the deadline and grace period does
not request a restart. Set an adequate container stop timeout, such as
120 seconds, to allow PostgreSQL to shut down.

The model status includes inference activity, native watchdog state, GPU
watchdog state, effective provider, and fallback counters. Analysis status
and scheduler metrics remain available through the existing API.

## Deployment and recovery

A hard native hang cannot safely be cancelled in Python. Restarting the
process interrupts recording and analysis in the container. The supervisor
must restart the same approved container and preserve its identity and data.
With Docker restart policy `no`, a stopped container remains stopped unless
an external supervisor starts it. With `unless-stopped`, Docker starts a
previously running container when the daemon starts. Do not enable both
Docker restart and an external supervisor for the same container.

After repeated GPU-loss exits, the existing watchdog can suspend GPU use
and allow CPU operation. Verify the effective provider and recording health
after recovery. A deliberate stop clears GPU restart history. A container
stop timeout must accommodate the AIO shutdown sequence.

The AIO observer is enabled by default. Setting
`KEYSTONE_NATIVE_WATCHDOG_EXTERNAL=0` disables the independent observer and
leaves only the Python-thread watchdog, which cannot detect a GIL-holding
native call. This setting is intended for environments that provide their
own process supervision.

The application cannot recover a kernel or GPU driver that remains
unavailable after a process restart. Check device health and use the
approved CPU-only recovery configuration when necessary.
