create_clock -name CLK -period 2 [get_ports clk]
create_generated_clock -name GEN -source [get_ports clk] -divide_by 1 [get_pins b1/Y]
