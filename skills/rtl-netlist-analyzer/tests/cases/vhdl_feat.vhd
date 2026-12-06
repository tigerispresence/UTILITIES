-- VHDL feature test (hand-checked expectations in tests/run_tests.py, t_vhdl_features).
library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

package feat_pkg is
  constant DEPTH : natural := 4;
  type cfg_t is record
    en   : std_logic;
    mode : std_logic_vector(1 downto 0);
  end record;
  function bits_for(n : natural) return natural;
end package;

package body feat_pkg is
  function bits_for(n : natural) return natural is
    variable r : natural := 0;
  begin
    while (2 ** r) < n loop
      r := r + 1;
    end loop;
    return r;
  end function;
end package body;

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use work.feat_pkg.all;

entity feat_leaf is
  generic (W : positive);                         -- no default: needs a generic map or -G
  port (CLK : in std_logic; D : in std_logic_vector(W-1 downto 0); Q : out std_logic_vector(W-1 downto 0);
        SPARE : out std_logic);
end entity;

architecture first of feat_leaf is                -- not used (the last architecture wins)
begin
  Q <= D;
  SPARE <= '0';
end architecture;

architecture rtl of feat_leaf is
begin
  process (CLK)
  begin
    if CLK'event and CLK = '1' then               -- W flops
      Q <= D;
    end if;
  end process;
  SPARE <= '1';
end architecture;

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use work.feat_pkg.all;

entity feat_top is
  generic (USE_ACC : boolean := true);
  port (clk, srst : in std_logic; cfg : in cfg_t; din : in std_logic_vector(7 downto 0);
        cnt_o : out unsigned(bits_for(10)-1 downto 0); acc_o : out std_logic_vector(7 downto 0);
        leaf_o : out std_logic_vector(2 downto 0); nq_o : out std_logic);
end entity;

architecture rtl of feat_top is
  component feat_leaf is
    generic (W : positive);
    port (CLK : in std_logic; D : in std_logic_vector(W-1 downto 0); Q : out std_logic_vector(W-1 downto 0);
          SPARE : out std_logic);
  end component;
  signal cnt : unsigned(bits_for(10)-1 downto 0);   -- bits_for(10) = 4 -> 4 flops
  signal acc : std_logic_vector(7 downto 0);
begin
  -- sync reset counter with record-field enable: 4 flops
  p_cnt : process (clk)
  begin
    if rising_edge(clk) then
      if srst = '1' then
        cnt <= (others => '0');
      elsif cfg.en = '1' then
        cnt <= cnt + 1;
      end if;
    end if;
  end process;
  cnt_o <= cnt;

  -- variable read before it is written: it holds state -> 8 flops for v, plus 8 for acc
  g_acc : if USE_ACC generate
    p_acc : process (clk)
      variable v : std_logic_vector(7 downto 0);
    begin
      if rising_edge(clk) then
        acc <= v;
        v := din xor v;
      end if;
    end process;
  end generate;
  acc_o <= acc;

  -- positional port map with open: 3 flops in the leaf
  u_leaf : feat_leaf generic map (3) port map (clk, din(2 downto 0), leaf_o, open);

  -- falling-edge flop: 1 flop
  process (clk)
  begin
    if falling_edge(clk) then
      nq_o <= cfg.mode(1);
    end if;
  end process;
end architecture;
