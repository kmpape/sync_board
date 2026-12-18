from syncboard import SyncBoard
from time import sleep
import logging

logging.basicConfig(level=logging.DEBUG, format="%(asctime)s [%(levelname)s] %(message)s")


with SyncBoard.connect() as sb:          # auto-discovers the port
    sb.initialise(led_board=True)        # attach boards + enable

    for ch in [8]:
        sb.leds.calibrate(ch, 5.0)
    
    input("Press Enter to end the test...")