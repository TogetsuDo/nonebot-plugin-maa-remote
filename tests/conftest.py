import nonebot

try:
    nonebot.get_driver()
except ValueError:
    nonebot.init(driver="~fastapi")

nonebot.load_plugin("nonebot_plugin_maa_remote")
