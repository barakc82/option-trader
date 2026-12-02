import time

from dateutil.relativedelta import relativedelta

from selenium.common import ElementNotVisibleException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from utilities.meitav.fill_in_operation import fill_in_operation, open_operation_window, find_current_bid_ask
from utilities.meitav.get_status import extract_status
from utilities.meitav.meitav_common import *
from utilities.meitav.spark_falling_knife import calculate_next_buy2
from utilities.meitav.start import start
from utilities.spreadsheet_operations import update_next_buy_in_spreadsheet, update_status_in_spreadsheet

def main(user, program_type):
    person_data = users_data[user]

    today = datetime.now()
    start_date = None
    target_date = today + relativedelta(months=3, days=-1)

    driver = start(user, program_type)

    try:
        status = extract_status(driver)
        if status['account_id'] != users_data[user][program_type]['account_id']:
            raise Exception("Username and program type mismatch")
        update_status_in_spreadsheet(user, program_type, status)

        open_operation_window(driver, operation_type='buy', security_id=1144708, target_date=target_date)
        bid, ask = find_current_bid_ask(driver, operation_type='buy')
        if bid and ask:
            holdings = status['holdings']
            ta35_3x_holding = holdings[1144708]
            if ask < ta35_3x_holding['last_price']:
                best_price_estimate = ask
            else:
                best_price_estimate = (bid + ask) / 2

            ta35_3x_holding['last_price'] = best_price_estimate

        # price, units = calculate_next_buy(user, program_type)
        price, units = calculate_next_buy2(status, ask)
        print(f"price = {price}, units = {units}")

        fill_in_operation(driver, units=units, price=price)

        update_next_buy_in_spreadsheet(user, program_type, price, f"{target_date:%d/%m/%Y}")

    finally:
        driver.quit()


if __name__ == "__main__":
    main(Barak, Hishtalmut)
