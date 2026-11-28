import logging
from pathlib import Path
from threading import Event, Thread
from time import sleep

from src.config.settings import ARTIFACTS, cache, engine
from src.services.domain import solve
from src.services.reconciliation import (claim_reconciliation,
                                         fail_reconciliation,
                                         run_reconciliation)
from src.services.workflow import claim, finish

HEARTBEAT = Path(ARTIFACTS) / 'worker-heartbeat'


def heartbeat(stop):
    while not stop.is_set():
        HEARTBEAT.touch()
        stop.wait(2)


def _run_case_job():
    job = claim()
    if not job:
        return False
    run_id, token, payload = job
    stop = Event()
    thread = Thread(target=heartbeat, args=(stop,), daemon=True)
    thread.start()
    try:
        result = solve(payload, engine)
        finish(run_id, token, result=result)
    except (ValueError, KeyError, TypeError) as exc:
        finish(run_id, token, error=str(exc)[:500])
    except Exception:
        logging.exception('Domain run failed: %s', run_id)
        finish(run_id, token, error='后台执行失败，请检查输入或查看 worker 日志。')
    finally:
        stop.set()
        thread.join()
    return True


def _run_recon_job():
    job = claim_reconciliation()
    if not job:
        return False
    recon_id, token = job
    stop = Event()
    thread = Thread(target=heartbeat, args=(stop,), daemon=True)
    thread.start()
    try:
        run_reconciliation(recon_id, token)
    except (ValueError, KeyError, TypeError) as exc:
        fail_reconciliation(recon_id, token, str(exc))
    except Exception:
        logging.exception('Reconciliation run failed: %s', recon_id)
        fail_reconciliation(recon_id, token, '对账执行失败，请检查输入或查看 worker 日志。')
    finally:
        stop.set()
        thread.join()
    return True


def work():
    HEARTBEAT.unlink(missing_ok=True)
    while True:
        try:
            HEARTBEAT.touch()
            # Single-batch jobs are scheduled first, then month-end reconciliations.
            if _run_case_job() or _run_recon_job():
                continue
            cache.brpop('worker:wake', timeout=1)
        except Exception:
            logging.exception('Worker loop failure')
            sleep(2)


if __name__ == '__main__':
    work()
