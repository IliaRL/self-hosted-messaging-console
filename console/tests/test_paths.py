from console import paths


def test_repo_paths_sit_under_the_root():
    assert paths.repo_path("signal", "local") == "/srv/app/signal"
    assert paths.config_path("telegram", "local") == "/srv/app/telegram/config.json"
    assert paths.message_path("signal", "local") == "/srv/app/signal/MESSAGE.md"
    assert paths.img_dir("signal", "local") == "/srv/app/signal/IMG's"


def test_service_cmds_cover_every_platform_host_verb():
    for platform in paths.PLATFORMS:
        for host in paths.HOSTS:
            table = paths.SERVICE_CMDS[(platform, host)]
            assert set(table) == {"up", "down", "restart", "status", "logs"}
