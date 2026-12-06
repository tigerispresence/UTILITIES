-- Round 4 (F10): black boxes with clock pins. ram16x8 is a component without an entity (pins from the
-- component; clk is its clock pin), u_x is a missing entity whose `clk` pin is on the clock net.
-- Hand answers: no clock-as-data rows; data nets dout / dx are not clocks; y_reg[0]/D is launched by u_ram
-- (clocked box); 8 + 8 + 1 = 17 flops (q1, y, z).
library ieee; use ieee.std_logic_1164.all;
entity r4_bbclk is port (clk : in std_logic; a : in std_logic_vector(3 downto 0); d : in std_logic_vector(7 downto 0);
  y : out std_logic_vector(7 downto 0); z : out std_logic); end;
architecture rtl of r4_bbclk is
  component ram16x8 is port (clk : in std_logic; addr : in std_logic_vector(3 downto 0);
    din : in std_logic_vector(7 downto 0); we : in std_logic; dout : out std_logic_vector(7 downto 0)); end component;
  signal q1 : std_logic_vector(7 downto 0); signal dout, dx : std_logic_vector(7 downto 0);
begin
  process (clk) begin if rising_edge(clk) then q1 <= d; y <= dout; z <= dx(0); end if; end process;
  u_ram : ram16x8 port map (clk => clk, addr => a, din => q1, we => '1', dout => dout);
  u_x : entity work.missing_ent port map (clk => clk, din => q1, dq => dx);
end;
