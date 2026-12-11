def main():

    log("Macro started")

    # Run 5 simple steps
    for step in range(1, 6):

        # Check if the user stopped the macro
        if stop_requested():
            log("Macro stopped by user")
            return

        log(f"Running step {step}/5")

        # Wait for 1 second before the next step
        sleep(1)

    log("Macro completed successfully")


main()