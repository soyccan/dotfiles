function kvmsel --description="List or select the monitor input source over DDC/CI (Linux: ddcutil; macOS: m1ddc)"
    argparse --max-args=1 'd/display=' 'h/help' -- $argv || return 1

    # VCP = "Virtual Control Panel". The VESA MCCS standard (Monitor Control Command
    # Set) defines numbered features (VCP codes) that DDC/CI can read (getvcp) and
    # write (setvcp) to change monitor settings such as brightness or input source.
    # Code 0x60 is "Input Source". The MCCS standard defines 0x0f = DisplayPort-1,
    # 0x10 = DisplayPort-2, 0x11 = HDMI-1, 0x12 = HDMI-2, which most brands follow.
    # Other values (e.g. 0x13 on this BenQ) are vendor-specific and must be read from
    # the monitor's own capabilities string.
    # Setting 0x60 is what switches the monitor's input (and, on this BenQ PD2705Q,
    # its built-in KVM USB hub).
    #
    # The table below maps each value to the aliases accepted on the command line.
    # 0x13 is "Unrecognized" to ddcutil on PD2705Q; "usbc" is an unverified guess.
    set --local alias_table \
        0f:dp,dp1,displayport,displayport1 \
        10:dp2,displayport2 \
        11:hdmi,hdmi1 \
        12:hdmi2 \
        13:usbc,usb-c,type-c

    if set --query _flag_help
        echo "Usage: kvmsel [-d|--display N] [input]"
        echo "  input: an alias or a hex VCP value (0x13 or 13)"
        echo "  Linux requires ddcutil; Apple Silicon macOS requires m1ddc (brew install m1ddc)"
        echo "  macOS display numbers: m1ddc display list; aliases do not indicate supported inputs"
        for entry in $alias_table
            set --local parts (string split --max=1 ':' -- $entry)
            echo "    0x$parts[1]  "(string replace --all ',' ', ' -- $parts[2])
        end
        return 0
    end

    set --local display 1
    if set --query _flag_display
        set display $_flag_display[-1]
    end
    if not string match --quiet --regex '^[1-9][0-9]*\z' -- $display
        echo "kvmsel: invalid display number '$display'" >&2
        return 1
    end

    set --local value
    if [ (count $argv) -eq 1 ]
        # Command substitution splits on newlines, which would bypass the checks below.
        if string match --quiet --regex '\n' -- $argv[1]
            echo "kvmsel: unknown input '$argv[1]'" >&2
            return 1
        end
        set --local arg (string lower -- $argv[1])
        for entry in $alias_table
            set --local parts (string split --max=1 ':' -- $entry)
            if contains -- $arg (string split ',' -- $parts[2])
                set value $parts[1]
                break
            end
        end
        if [ "$value" = "" ]
            set --local raw (string replace --regex '^0x' '' -- $arg)
            if not string match --quiet --regex '^[0-9a-f]{1,2}\z' -- $raw
                echo "kvmsel: unknown input '$argv[1]'" >&2
                return 1
            end
            set value (printf '%02x' "0x$raw")
        end
    end

    # Each backend supplies its command, read/write arguments, and value format.
    # The remaining flow handles probing, listing, validation, and switching.
    set --local platform (uname -s)
    set --local ddc
    set --local read_args
    set --local write_args
    set --local write_value "0x$value"
    set --local capability_query 0
    switch $platform
        case Linux
            set ddc ddcutil --display $display
            set read_args getvcp 60
            set write_args setvcp 60
            set capability_query 1
        case Darwin
            set ddc m1ddc display $display
            set read_args get input
            set write_args set input
            if [ "$value" != "" ]
                # m1ddc expects decimal; the public CLI accepts hexadecimal.
                set write_value (printf '%d' "0x$value")
            end
        case '*'
            echo "kvmsel: only Linux and Apple Silicon macOS are supported" >&2
            return 1
    end

    if not type --quiet $ddc[1]
        echo "kvmsel: $ddc[1] is not installed" >&2
        if [ "$platform" = Darwin ]
            echo "Install with: brew install m1ddc (Apple Silicon only)" >&2
        end
        return 1
    end

    set --local current
    # Linux probes permissions before querying capabilities. macOS writes directly
    # so a monitor that cannot report its current input can still be switched.
    if [ $capability_query -eq 1 ] || [ "$value" = "" ]
        set current ($ddc $read_args 2>&1)
        set --local rc $status
        if [ "$platform" = Linux ] && [ $rc -ne 0 ] && [ (id --user) -ne 0 ]
            set ddc sudo $ddc
            set current ($ddc $read_args 2>&1)
            set rc $status
        end
        if [ $rc -ne 0 ]
            if [ (count $current) -gt 0 ]
                printf '%s\n' $current >&2
            end
            echo "kvmsel: cannot read the input source of display $display" >&2
            if [ "$platform" = Darwin ]
                echo "Check the display number with: m1ddc display list" >&2
            end
            return 1
        end
    end

    set --local supported
    if [ $capability_query -eq 1 ]
        set --local caps ($ddc capabilities)
        if [ $status -ne 0 ]
            echo "kvmsel: cannot read the capabilities of display $display" >&2
            return 1
        end
        # Each line: "<hex> <name>", e.g. "0f DisplayPort-1".
        set supported (printf '%s\n' $caps | awk '
            /^[ \t]*Feature: 60 /   { f = 1; next }
            /^[ \t]*Feature:/       { f = 0 }
            f && /^[ \t]+[0-9A-Fa-f][0-9A-Fa-f]: / {
                v = $1; sub(/:$/, "", v)
                name = $0; sub(/^[ \t]+[0-9A-Fa-f][0-9A-Fa-f]: /, "", name)
                print tolower(v), name
            }')
    else
        # m1ddc has no capability query; never label these as advertised inputs.
        for entry in $alias_table
            set --local parts (string split --max=1 ':' -- $entry)
            set --append supported "$parts[1] (unverified)"
        end
    end

    if [ "$value" = "" ]
        if [ "$platform" = Darwin ]
            echo "Display $display current input (decimal): $current"
            echo "Known aliases (m1ddc cannot query supported inputs):"
            echo "  usbc / 0x13 is an unverified BenQ alias; use documented hex values for other displays"
        else
            printf '%s\n' $current
            echo "Advertised inputs:"
        end
        if [ (count $supported) -eq 0 ]
            echo "  (none found)"
        end
        for line in $supported
            set --local fields (string split --max=1 ' ' -- $line)
            set --local names
            for entry in $alias_table
                set --local parts (string split --max=1 ':' -- $entry)
                if [ "$parts[1]" = "$fields[1]" ]
                    set names (string replace --all ',' ', ' -- $parts[2])
                    break
                end
            end
            if [ "$names" != "" ]
                echo "  0x$fields[1]  $fields[2]  -> $names"
            else
                echo "  0x$fields[1]  $fields[2]"
            end
        end
        return 0
    end

    if [ $capability_query -eq 1 ]; and not printf '%s\n' $supported | string match --quiet --regex "^$value "
        echo "kvmsel: 0x$value is not advertised by display $display (run kvmsel to list)" >&2
        return 1
    end

    echo "Switching display $display input to 0x$value ..."
    $ddc $write_args $write_value || return
    # Switching may disconnect DDC; a failed readback does not undo the write.
    sleep 2
    $ddc $read_args 2>/dev/null
    if [ $status -ne 0 ]
        echo "kvmsel: switch command sent, but readback failed; check the input on the monitor" >&2
    end
    return 0
end
