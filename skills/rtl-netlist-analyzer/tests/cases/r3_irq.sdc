create_clock -name clk -period 10 [get_ports clk]
create_clock -name irq_vclk -period 37
set_input_delay -clock irq_vclk 0 [get_ports irq_i*]
set_input_delay -clock clk 1 [get_ports d]
