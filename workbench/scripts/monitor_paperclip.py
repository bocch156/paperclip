#!/usr/bin/env python3
"""兼容旧版 pjob-paperclip-monitor 入口，底层统一委托给 pjob_monitor（target=paperclip）。"""

from typing import Optional, Sequence

import pjob_monitor

TERMINAL = pjob_monitor.TERMINAL
DEFAULT_API_URL = pjob_monitor.DEFAULT_API_URL
normalize_api_url = pjob_monitor.normalize_api_url
clear_paperclip_fallback_monitor = pjob_monitor.clear_paperclip_fallback_monitor
post_paperclip_comment = pjob_monitor.post_paperclip_comment
observe = pjob_monitor.observe
policy = pjob_monitor.policy
deliver = pjob_monitor.deliver
monitor = pjob_monitor.monitor


def main(argv: Optional[Sequence[str]] = None) -> None:
    """Paperclip 监控器兼容命令行入口。"""
    pjob_monitor.main(argv, default_target="paperclip")


if __name__ == "__main__":
    main()
