import asyncio, logging, os, sys
from aiogram import Bot, Dispatcher, types

logging.basicConfig(level=logging.INFO, stream=sys.stdout, force=True)
print("MAIN ЗАПУЩЕН", flush=True)

dp = Dispatcher()

@dp.message()
async def echo(message: types.Message):
    await message.answer("Бот работает", parse_mode=None)

async def main():
    token = os.getenv("BOT_TOKEN") or os.getenv("TOKEN")
    if not token:
        print("НЕТ ТОКЕНА", flush=True)
        return
    bot = Bot(token)
    await bot.delete_webhook()
    await dp.start_polling(bot)

asyncio.run(main())
