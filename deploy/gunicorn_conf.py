"""Keep the Agent scheduler in the same process as the bounded HTTP queue."""


def post_worker_init(worker):
    if worker.cfg.workers != 1:
        worker.log.error("Agent refresh requires a single web worker")
        return
    if getattr(worker, "agent_refresh_stop", None) is None:
        import agent_refresh

        worker.agent_refresh_stop = agent_refresh.start()
        worker.log.info("Agent refresh scheduler started")


def worker_exit(server, worker):
    stop = getattr(worker, "agent_refresh_stop", None)
    if stop is not None:
        stop.set()
